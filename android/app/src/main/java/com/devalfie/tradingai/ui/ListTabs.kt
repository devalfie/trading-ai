package com.devalfie.tradingai.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Card
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.SegmentedButton
import androidx.compose.material3.SegmentedButtonDefaults
import androidx.compose.material3.SingleChoiceSegmentedButtonRow
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.ActivityEntry
import com.devalfie.tradingai.data.DailyPnl
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.PositionDto
import com.devalfie.tradingai.data.Snapshot
import com.devalfie.tradingai.data.TradeDto
import com.devalfie.tradingai.ui.theme.pnlColor

fun LazyListScope.positionItems(snapshot: Snapshot) {
    val c = snapshot.account.currency
    if (snapshot.positions.isEmpty()) item { Text("No open positions.") }
    items(snapshot.positions, key = { "pos-" + it.symbol + it.side }) { PositionRow(it, c) }
}

fun LazyListScope.historyItems(snapshot: Snapshot, showDaily: Boolean, onToggle: (Boolean) -> Unit, onWhy: (TradeDto) -> Unit = {}) {
    val c = snapshot.account.currency
    val daily = snapshot.dailyPnl
    if (daily != null) {
        item(key = "history-toggle") {
            SingleChoiceSegmentedButtonRow(Modifier.fillMaxWidth()) {
                SegmentedButton(selected = !showDaily, onClick = { onToggle(false) }, shape = SegmentedButtonDefaults.itemShape(0, 2)) {
                    Text("Trades")
                }
                SegmentedButton(selected = showDaily, onClick = { onToggle(true) }, shape = SegmentedButtonDefaults.itemShape(1, 2)) {
                    Text("Daily P&L")
                }
            }
        }
    }
    if (showDaily && daily != null) {
        if (daily.isEmpty()) item { Text("No daily history yet.") }
        items(daily, key = { "day-" + it.date }) { DailyRow(it, c) }
    } else {
        if (snapshot.trades.isEmpty()) item { Text("No closed trades yet.") }
        items(snapshot.trades, key = { "trade-" + it.tradeId }) { TradeRow(it, c, onWhy) }
    }
}

fun LazyListScope.activityItems(feed: List<ActivityEntry>, onWhy: (ActivityEntry) -> Unit = {}) {
    item(key = "activity-hint") {
        Text(
            "Live: new entries appear every 15 seconds while the app is open.",
            style = MaterialTheme.typography.bodySmall,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
    }
    if (feed.isEmpty()) item { Text("No activity yet.") }
    items(feed, key = { "act-" + it.id }) { ActivityRow(it, onWhy) }
}

@Composable
private fun PositionRow(p: PositionDto, currency: String) {
    SectionCard {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text("${p.symbol} · ${if (p.side == "sell") "Short" else "Long"} ${Format.quantity(p.quantity)}", fontWeight = FontWeight.SemiBold)
            Text(
                Format.signedMoney(p.unrealisedPnl, currency) + (p.unrealisedPnlPct?.let { " (${Format.percent(it)})" } ?: ""),
                color = pnlColor(p.unrealisedPnl),
            )
        }
        LabelValue("Entry", Format.money(p.avgEntryPrice, currency))
        p.lastPrice?.let { LabelValue("Last", Format.money(it, currency)) }
        LabelValue("Value", Format.money(p.marketValue, currency))
        if (p.sleeve) LabelValue("Held by", "Monthly fund mix")
        LabelValue("Stop loss", p.stopLoss?.let { Format.money(it, currency) } ?: "None")
        if (p.brokerStop) LabelValue("Stop held at broker", "Yes")
        LabelValue("Take profit", p.takeProfit?.let { Format.money(it, currency) } ?: "None")
        p.openedAt?.let { LabelValue("Opened", Format.timestamp(it)) }
    }
}

@Composable
private fun TradeRow(t: TradeDto, currency: String, onWhy: (TradeDto) -> Unit) {
    SectionCard {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text("${t.symbol} · ${if (t.side == "sell") "Short" else "Long"} ${Format.quantity(t.quantity)}", fontWeight = FontWeight.SemiBold)
            Text("${Format.signedMoney(t.netPnl, currency)} (${Format.percent(t.pnlPct)})", color = pnlColor(t.netPnl))
        }
        LabelValue("In / out", "${Format.money(t.entryPrice, currency)} → ${Format.money(t.exitPrice, currency)}")
        LabelValue("Closed", Format.timestamp(t.exitTime))
        t.strategy?.let { LabelValue("Strategy", it) }
        if (t.explanationId != null) TextButton(onClick = { onWhy(t) }) { Text("Why?") }
    }
}

@Composable
private fun DailyRow(d: DailyPnl, currency: String) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text(Format.date(d.date), fontWeight = FontWeight.SemiBold)
                Text("${Format.signedMoney(d.pnl, currency)} (${Format.percent(d.pnlPct)})", color = pnlColor(d.pnl))
            }
            val extra = buildList {
                add("${d.trades} trade${if (d.trades == 1) "" else "s"}")
                add("realised ${Format.signedMoney(d.realisedPnl, currency)}")
                if (d.interest != 0.0) add("interest ${Format.signedMoney(d.interest, currency)} (not in P&L)")
                if (d.netFlows != 0.0) add("deposits/withdrawals ${Format.signedMoney(d.netFlows, currency)}")
            }.joinToString(" · ")
            Text(extra, style = MaterialTheme.typography.bodySmall, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
    }
}

@Composable
private fun ActivityRow(a: ActivityEntry, onWhy: (ActivityEntry) -> Unit) {
    val color = when (a.level) {
        "critical" -> MaterialTheme.colorScheme.error
        "warning" -> MaterialTheme.colorScheme.tertiary
        else -> MaterialTheme.colorScheme.onSurface
    }
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(horizontal = 16.dp, vertical = 12.dp), verticalArrangement = Arrangement.spacedBy(2.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text(Format.activityKind(a.kind), fontWeight = FontWeight.SemiBold, color = color)
                Text(Format.timestamp(a.at), style = MaterialTheme.typography.bodySmall)
            }
            Text(a.message, style = MaterialTheme.typography.bodyMedium)
            if (a.explanationId != null) TextButton(onClick = { onWhy(a) }) { Text("Why?") }
        }
    }
}
