package com.devalfie.tradingai.ui

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.background
import androidx.compose.foundation.isSystemInDarkTheme
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.Path
import androidx.compose.ui.graphics.PathEffect
import androidx.compose.ui.graphics.StrokeCap
import androidx.compose.ui.graphics.StrokeJoin
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.ForwardDto
import com.devalfie.tradingai.data.ForwardPointDto

/** One line of the chart. The same colour marks its row below, which serves as the legend. */
private class Series(val key: String, val light: Long, val dark: Long, val value: (ForwardPointDto) -> Double) {
    fun colour(isDark: Boolean) = Color(if (isDark) dark else light)
}

private val SERIES = listOf(
    Series("engine", 0xFF257DE0, 0xFF338CED) { it.engine },
    Series("cash", 0xFFF47230, 0xFFE76624) { it.cash },
    Series("fund", 0xFF00B894, 0xFF00A888) { it.fund },
    Series("mix", 0xFFF2A600, 0xFFD28E05) { it.mix },
)

private const val STAKE = 1_000.0

/** "Is this making more than cash or a share fund would?", answered first and in pounds. */
@Composable
fun ForwardCard(f: ForwardDto) {
    val dark = isSystemInDarkTheme()
    SectionCard("Beating cash or a share fund?") {
        Text(f.headline, style = MaterialTheme.typography.headlineSmall, fontWeight = FontWeight.SemiBold)
        Text(f.detail, style = MaterialTheme.typography.bodyMedium)
        val cash = f.comparisons.firstOrNull { it.key == "cash" }
        if (cash != null) {
            Text(
                "£1,000 put in on ${Format.date(f.first.orEmpty())} would be, at ${Format.date(f.last.orEmpty())}:",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
            MoneyRow(SERIES[0].colour(dark), "The engine", cash.engine, strong = true)
            f.comparisons.forEach { c ->
                val series = SERIES.firstOrNull { it.key == c.key } ?: return@forEach
                MoneyRow(series.colour(dark), c.label, c.other)
                if (f.days >= f.minDays) {
                    Text(c.sentence, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
            }
        }
        if (f.points.size >= 2) ForwardChart(f.points, dark)
        if (f.status != "no_record" && f.status != "untrusted") {
            Text(
                "${f.days} market days, ${f.trades} trades" +
                    (if (f.missed > 0) ", ${f.missed} days with no record" else "") +
                    ". These are the engine's orders written down before each result, with modelled costs. " +
                    "It is not your account balance.",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
    }
}

@Composable
private fun MoneyRow(colour: Color, label: String, total: Double, strong: Boolean = false) {
    val weight = if (strong) FontWeight.SemiBold else FontWeight.Normal
    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically, horizontalArrangement = Arrangement.spacedBy(8.dp)) {
        Box(Modifier.size(10.dp).background(colour, CircleShape))
        Text(label, Modifier.weight(1f), style = MaterialTheme.typography.bodyMedium, fontWeight = weight)
        Text(Format.money(STAKE * (1 + total), "GBP"), style = MaterialTheme.typography.bodyMedium, fontWeight = weight)
    }
}

/** All four on one scale, with a grey line where the money started. */
@Composable
private fun ForwardChart(points: List<ForwardPointDto>, dark: Boolean) {
    val baseline = MaterialTheme.colorScheme.outlineVariant
    val values = points.flatMap { p -> SERIES.map { it.value(p) } } + 0.0
    val low = values.min()
    val span = (values.max() - low).takeIf { it > 0 } ?: 1.0
    Canvas(
        Modifier
            .fillMaxWidth()
            .height(160.dp)
            .semantics { contentDescription = "Chart of the engine against cash and a share fund since the record began" },
    ) {
        fun y(v: Double) = (size.height * (1 - (v - low) / span)).toFloat()
        fun x(i: Int) = size.width * i / (points.size - 1)
        drawLine(baseline, Offset(0f, y(0.0)), Offset(size.width, y(0.0)), strokeWidth = 1.dp.toPx())
        // Drawn back to front so the engine's line stays on top.
        SERIES.asReversed().forEach { s ->
            val path = Path()
            points.forEachIndexed { i, p ->
                if (i == 0) path.moveTo(x(i), y(s.value(p))) else path.lineTo(x(i), y(s.value(p)))
            }
            val dashes = if (s.key == "mix") PathEffect.dashPathEffect(floatArrayOf(6.dp.toPx(), 4.dp.toPx())) else null
            val width = if (s.key == "engine") 3.dp.toPx() else 2.dp.toPx()
            drawPath(path, s.colour(dark), style = Stroke(width, cap = StrokeCap.Round, join = StrokeJoin.Round, pathEffect = dashes))
        }
    }
}
