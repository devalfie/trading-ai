package com.devalfie.tradingai.explain

import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.ModalBottomSheet
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.ui.theme.pnlColor

/** The "Why?" sheet, opened from a trade or an activity entry. */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun WhySheet(state: WhyState, currency: String, onRetry: () -> Unit, onDismiss: () -> Unit) {
    ModalBottomSheet(onDismissRequest = onDismiss) {
        Column(
            Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(horizontal = 20.dp).padding(bottom = 32.dp),
            verticalArrangement = Arrangement.spacedBy(12.dp),
        ) {
            when (state) {
                WhyState.Loading -> Box(Modifier.fillMaxWidth().padding(24.dp), contentAlignment = Alignment.Center) { CircularProgressIndicator() }
                WhyState.NotSaved -> Text("No explanation saved for this trade. Trades placed before explanations were switched on don't have one.")
                is WhyState.Failed -> {
                    Text(state.message, color = MaterialTheme.colorScheme.error)
                    TextButton(onClick = onRetry) { Text("Try again") }
                }
                is WhyState.Loaded -> Body(state.explanation, currency)
            }
        }
    }
}

@Composable
private fun Body(e: Explanation, currency: String) {
    Text("Why ${e.symbol}?", style = MaterialTheme.typography.titleLarge, fontWeight = FontWeight.SemiBold)
    Text(e.headline, style = MaterialTheme.typography.bodyLarge)
    Line("Confidence", ExplainText.confidence(e))
    e.regimeText?.let { Line("Market", it) }
    e.strategyId?.let { Line("Strategy", it) }
    e.signalAt?.let { Line("Signal at", Format.timestamp(it)) }

    if (e.reasons.isNotEmpty()) {
        Text("Signals", style = MaterialTheme.typography.titleMedium)
        e.reasons.forEach { r ->
            Column(verticalArrangement = Arrangement.spacedBy(2.dp)) {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                    Text(r.source, fontWeight = FontWeight.SemiBold)
                    Text(ExplainText.direction(r.direction), color = MaterialTheme.colorScheme.onSurfaceVariant)
                }
                Text(r.text, style = MaterialTheme.typography.bodyMedium)
                StrengthBar(ExplainText.strengthFraction(r.strength))
            }
        }
    }

    if (e.riskText.isNotEmpty()) {
        Text("Risk and sizing", style = MaterialTheme.typography.titleMedium)
        e.riskText.forEach { Text("• $it", style = MaterialTheme.typography.bodyMedium) }
        e.risk?.adjustments?.forEach { Text("• $it", style = MaterialTheme.typography.bodyMedium) }
    }

    e.exit?.let { x ->
        Text(ExplainText.exitTitle(x.kind), style = MaterialTheme.typography.titleMedium)
        Text(x.text, style = MaterialTheme.typography.bodyMedium)
        x.price?.let { Line("Exit price", Format.money(it, currency)) }
        x.at?.let { Line("Closed", Format.timestamp(it)) }
        x.netPnl?.let { Line("Result", Format.signedMoney(it, currency), pnlColor(it)) }
    }
}

@Composable
private fun Line(label: String, value: String, color: androidx.compose.ui.graphics.Color? = null) {
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
        Text(label, color = MaterialTheme.colorScheme.onSurfaceVariant)
        Text(value, color = color ?: MaterialTheme.colorScheme.onSurface)
    }
}

@Composable
private fun StrengthBar(fraction: Float) {
    Box(Modifier.fillMaxWidth().height(6.dp).clip(RoundedCornerShape(3.dp)).background(MaterialTheme.colorScheme.surfaceVariant)) {
        Box(Modifier.fillMaxWidth(fraction).height(6.dp).background(MaterialTheme.colorScheme.primary))
    }
}

