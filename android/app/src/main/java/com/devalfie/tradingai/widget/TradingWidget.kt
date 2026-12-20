package com.devalfie.tradingai.widget

import android.app.KeyguardManager
import android.content.Context
import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.Paint
import android.graphics.Path
import androidx.compose.runtime.Composable
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.unit.DpSize
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.glance.GlanceId
import androidx.glance.GlanceModifier
import androidx.glance.Image
import androidx.glance.ImageProvider
import androidx.glance.LocalSize
import androidx.glance.action.clickable
import androidx.glance.appwidget.GlanceAppWidget
import androidx.glance.appwidget.GlanceAppWidgetManager
import androidx.glance.appwidget.GlanceAppWidgetReceiver
import androidx.glance.appwidget.SizeMode
import androidx.glance.action.actionStartActivity
import androidx.glance.appwidget.cornerRadius
import androidx.glance.appwidget.provideContent
import androidx.glance.appwidget.updateAll
import androidx.glance.background
import androidx.glance.layout.Alignment
import androidx.glance.layout.Column
import androidx.glance.layout.Row
import androidx.glance.layout.Spacer
import androidx.glance.layout.fillMaxSize
import androidx.glance.layout.fillMaxWidth
import androidx.glance.layout.height
import androidx.glance.layout.padding
import androidx.glance.layout.size
import androidx.glance.layout.width
import androidx.glance.semantics.contentDescription
import androidx.glance.semantics.semantics
import androidx.glance.text.FontWeight
import androidx.glance.text.Text
import androidx.glance.text.TextStyle
import androidx.glance.unit.ColorProvider
import com.devalfie.tradingai.MainActivity
import com.devalfie.tradingai.data.DemoRepository
import com.devalfie.tradingai.security.OfflineCache
import com.devalfie.tradingai.security.SettingsStore
import java.time.Instant

/**
 * Home-screen widget. Reads only the encrypted offline cache (or demo data); it never holds a
 * token and never touches the network. BackgroundSync refreshes the cache and redraws it.
 */
class TradingWidget : GlanceAppWidget() {

    override val sizeMode = SizeMode.Responsive(setOf(SMALL, MEDIUM))

    override suspend fun provideGlance(context: Context, id: GlanceId) {
        val content = load(context)
        provideContent { WidgetBody(content) }
    }

    @Composable
    private fun WidgetBody(c: WidgetContent) {
        val medium = LocalSize.current.width >= MEDIUM.width
        val pnlColor = when (c.up) {
            true -> Color(0xFF1B873F)
            false -> Color(0xFFC62828)
            null -> Color(0xFF888888)
        }
        val dot = when (c.state) {
            EngineState.Running -> Color(0xFF1B873F)
            EngineState.Paused -> Color(0xFFF9A825)
            EngineState.Halted -> Color(0xFFC62828)
            EngineState.Unknown -> Color(0xFF888888)
        }
        val fg = ColorProvider(Color(0xFFECECEC))
        val muted = ColorProvider(Color(0xFFAAAAAA))
        Column(
            GlanceModifier.fillMaxSize().background(Color(0xFF1E1E22)).cornerRadius(16.dp).padding(12.dp)
                .clickable(actionStartActivity<MainActivity>())
                .semantics { contentDescription = c.description },
        ) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Spacer(GlanceModifier.size(10.dp).cornerRadius(5.dp).background(dot))
                Spacer(GlanceModifier.width(6.dp))
                Text(c.state.label, style = TextStyle(color = muted, fontSize = 12.sp))
            }
            Spacer(GlanceModifier.height(4.dp))
            Text("Today", style = TextStyle(color = muted, fontSize = 12.sp))
            Text(c.pnl, style = TextStyle(color = ColorProvider(pnlColor), fontSize = 20.sp, fontWeight = FontWeight.Bold))
            if (c.pnlPct.isNotEmpty()) Text(c.pnlPct, style = TextStyle(color = ColorProvider(pnlColor), fontSize = 12.sp))
            if (medium) {
                Spacer(GlanceModifier.height(4.dp))
                Text("Equity ${c.equity}", style = TextStyle(color = fg, fontSize = 13.sp))
                if (c.spark.size >= 2) {
                    Image(
                        ImageProvider(sparkline(c.spark, pnlColor.toArgb())), contentDescription = null,
                        modifier = GlanceModifier.fillMaxWidth().height(40.dp),
                    )
                }
            }
            Text(
                (if (c.stale) "⚠ " else "") + "Updated ${c.updated}" + if (c.hidden && c.state != EngineState.Unknown) " · open app to show amounts" else "",
                style = TextStyle(color = muted, fontSize = 10.sp),
            )
        }
    }

    companion object {
        val SMALL = DpSize(110.dp, 110.dp)
        val MEDIUM = DpSize(250.dp, 110.dp)

        suspend fun load(context: Context, now: Instant = Instant.now()): WidgetContent {
            val demo = SettingsStore(context).isDemo()
            val snapshot = if (demo) DemoRepository().snapshot("1d") else OfflineCache(context).load()
            val prefs = WidgetPrefs(context)
            val locked = context.getSystemService(KeyguardManager::class.java)?.isDeviceLocked ?: true
            return WidgetModel.build(snapshot, now, locked, prefs.lastUnlock, prefs.privacyMode)
        }

        private fun sparkline(values: List<Double>, color: Int): Bitmap {
            val w = 400
            val h = 80
            val bmp = Bitmap.createBitmap(w, h, Bitmap.Config.ARGB_8888)
            val pts = WidgetModel.sparkPoints(values, w.toFloat(), h.toFloat())
            if (pts.isEmpty()) return bmp
            val path = Path().apply {
                moveTo(pts.first().first, pts.first().second)
                pts.drop(1).forEach { (x, y) -> lineTo(x, y) }
            }
            Canvas(bmp).drawPath(path, Paint(Paint.ANTI_ALIAS_FLAG).apply { this.color = color; style = Paint.Style.STROKE; strokeWidth = 4f })
            return bmp
        }

        private fun Color.toArgb(): Int = android.graphics.Color.argb(
            (alpha * 255).toInt(), (red * 255).toInt(), (green * 255).toInt(), (blue * 255).toInt(),
        )
    }
}

class TradingWidgetReceiver : GlanceAppWidgetReceiver() {
    override val glanceAppWidget: GlanceAppWidget = TradingWidget()
}

object WidgetUpdater {
    suspend fun updateAll(context: Context) {
        runCatching {
            if (GlanceAppWidgetManager(context).getGlanceIds(TradingWidget::class.java).isNotEmpty()) {
                TradingWidget().updateAll(context)
            }
        }
        EngineTileService.requestUpdate(context)
    }
}
