package com.devalfie.tradingai.ui

import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.FilterChip
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.AccountSummary
import com.devalfie.tradingai.data.EquityCurve
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.Insights
import com.devalfie.tradingai.data.Performance
import com.devalfie.tradingai.data.RiskStatus
import com.devalfie.tradingai.data.Snapshot
import com.devalfie.tradingai.data.StatusDto
import com.devalfie.tradingai.ui.theme.pnlColor
import kotlinx.serialization.json.JsonPrimitive
import kotlinx.serialization.json.doubleOrNull

val EQUITY_RANGES = listOf("1d", "1w", "1m", "3m", "1y", "all")

data class ControlCallbacks(
    val onPause: () -> Unit,
    val onResume: () -> Unit,
    val onKill: () -> Unit,
    val onLimits: () -> Unit = {},
    val onStrategies: () -> Unit = {},
)

fun LazyListScope.overviewItems(
    snapshot: Snapshot,
    equityRange: String,
    onRange: (String) -> Unit,
    hasControls: Boolean,
    busyAction: String?,
    controls: ControlCallbacks,
) {
    val c = snapshot.account.currency
    // The server's own book only: the forward record is not per account.
    snapshot.forward?.takeIf { snapshot.book == null }?.let { f -> item(key = "forward") { ForwardCard(f) } }
    item(key = "account") { AccountCard(snapshot.account, snapshot.positions.size) }
    snapshot.execution?.takeIf { it.fills > 0 }?.let { ex -> item(key = "execution") { ExecutionCard(ex, c) } }
    if (hasControls) {
        item(key = "controls") { ControlsCard(snapshot.status, snapshot.risk, busyAction, controls) }
    } else {
        item(key = "view-only") { ViewOnlyCard() }
    }
    snapshot.equity?.let { curve -> item(key = "equity") { EquityCard(curve, c, equityRange, onRange) } }
    snapshot.performance?.let { perf -> item(key = "performance") { PerformanceCard(perf, c) } }
    snapshot.risk?.let { risk -> item(key = "risk") { RiskCard(risk, c) } }
    if (!snapshot.analyticsAvailable) {
        item(key = "no-analytics") {
            Text(
                "Charts and performance need the server's database. They appear here once the engine runs without --no-db.",
                style = MaterialTheme.typography.bodySmall,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
    }
}

@Composable
private fun AccountCard(account: AccountSummary, openPositions: Int) {
    val c = account.currency
    SectionCard {
        Text("Equity", style = MaterialTheme.typography.labelLarge)
        Text(Format.money(account.equity, c), style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.SemiBold)
        val pounds = account.gbp
        pounds?.let { Text("About ${Format.money(it.equity, "GBP")}", style = MaterialTheme.typography.titleMedium) }
        Text("Today ${Format.signedMoney(account.dailyPnl, c)}", color = pnlColor(account.dailyPnl))
        account.weeklyPnl?.let { LabelValue("This week", Format.signedMoney(it, c), pnlColor(it)) }
        LabelValue("Cash", Format.money(account.cash, c) + (pounds?.let { " (about ${Format.money(it.cash, "GBP")})" } ?: ""))
        LabelValue("Buying power", Format.money(account.buyingPower, c))
        LabelValue(
            "Total P&L",
            Format.signedMoney(account.totalPnl, c) + (pounds?.let { " (about ${Format.signedMoney(it.totalPnl, "GBP")})" } ?: ""),
            pnlColor(account.totalPnl),
        )
        account.unrealisedPnl?.let { LabelValue("Unrealised P&L", Format.signedMoney(it, c), pnlColor(it)) }
        LabelValue("Drawdown from peak", Format.percent(-account.currentDrawdown))
        account.maxDrawdown?.let { LabelValue("Worst drawdown", Format.percent(-it)) }
        LabelValue("Open positions", openPositions.toString())
        LabelValue("Mode", account.mode.replaceFirstChar { it.uppercase() })
        pounds?.let {
            Text(
                "Pounds at ${String.format(java.util.Locale.ROOT, "$%.4f", it.rate)} to £1, the rate on ${Format.date(it.rateDate)}.",
                style = MaterialTheme.typography.bodySmall,
            )
        }
        Text("As of ${Format.timestamp(account.asOf)}", style = MaterialTheme.typography.bodySmall)
    }
}

@Composable
private fun ViewOnlyCard() {
    SectionCard("Engine controls") {
        Text(
            "This phone can only view, so it has no pause button or kill switch. To add them, pair it again with " +
                "control rights: run  trading-ai pair --name \"My phone\" --scopes read,control  on the server.",
            style = MaterialTheme.typography.bodyMedium,
        )
    }
}

@Composable
private fun ControlsCard(status: StatusDto?, risk: RiskStatus?, busy: String?, cb: ControlCallbacks) {
    val halted = status?.paused == true || status?.riskHalted == true || risk?.circuitBreaker?.tripped == true
    SectionCard("Engine controls") {
        Text(
            when {
                busy != null -> busy
                halted -> "Trading is stopped. Resuming needs your fingerprint, face or PIN."
                else -> "Trading is running. Pause stops new orders; the kill switch also closes every position."
            },
            style = MaterialTheme.typography.bodyMedium,
        )
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            if (halted) {
                Button(onClick = cb.onResume, enabled = busy == null, modifier = Modifier.weight(1f)) { Text("Resume") }
            } else {
                OutlinedButton(onClick = cb.onPause, enabled = busy == null, modifier = Modifier.weight(1f)) { Text("Pause") }
            }
            Button(
                onClick = cb.onKill,
                enabled = busy == null,
                colors = ButtonDefaults.buttonColors(
                    containerColor = MaterialTheme.colorScheme.error,
                    contentColor = MaterialTheme.colorScheme.onError,
                ),
                modifier = Modifier.weight(1f),
            ) { Text("Kill switch") }
        }
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
            TextButton(onClick = cb.onLimits) { Text("Trading limits") }
            TextButton(onClick = cb.onStrategies) { Text("Strategies") }
        }
    }
}

@Composable
private fun EquityCard(curve: EquityCurve, currency: String, range: String, onRange: (String) -> Unit) {
    SectionCard("Equity over time") {
        Row(Modifier.horizontalScroll(rememberScrollState()), horizontalArrangement = Arrangement.spacedBy(4.dp)) {
            EQUITY_RANGES.forEach { r ->
                FilterChip(selected = r == range, onClick = { onRange(r) }, label = { Text(r.uppercase()) })
            }
        }
        val change = Insights.curveChange(curve.points)
        if (change == null) {
            Text("Not enough history for this range yet.", style = MaterialTheme.typography.bodyMedium)
        } else {
            val (abs, pct) = change
            Text(
                "${Format.signedMoney(abs, currency)} (${Format.percent(pct)}) over ${if (range == "all") "all time" else range.uppercase()}",
                color = pnlColor(abs),
            )
            LineChart(
                values = curve.points.map { it.equity },
                color = pnlColor(abs),
                description = "Equity chart, ${Format.signedMoney(abs, currency)} over the selected range",
            )
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text(Format.timestamp(curve.points.first().t), style = MaterialTheme.typography.bodySmall)
                Text(Format.timestamp(curve.points.last().t), style = MaterialTheme.typography.bodySmall)
            }
        }
    }
}

@Composable
private fun PerformanceCard(p: Performance, c: String) {
    SectionCard("Performance (all time)") {
        LabelValue("Return", Format.percent(p.totalReturn), pnlColor(p.totalReturn))
        LabelValue("Trading P&L (excl. deposits)", Format.signedMoney(p.totalPnl, c), pnlColor(p.totalPnl))
        if (p.interest != 0.0) {
            LabelValue("Interest on idle cash (not in P&L)", Format.signedMoney(p.interest, c), pnlColor(p.interest))
        }
        LabelValue("Net deposits", Format.money(p.netDeposits, c))
        LabelValue("Closed trades", p.trades.toString())
        if (p.trades > 0) {
            LabelValue("Win rate", Format.plainPercent(p.winRate))
            LabelValue("Average win / loss", "${Format.money(p.avgWin, c)} / ${Format.money(p.avgLoss, c)}")
            LabelValue("Expectancy per trade", Format.signedMoney(p.expectancy, c), pnlColor(p.expectancy))
        }
        if (p.sleeveTrades > 0) {
            LabelValue(
                "Fund mix sales (counted apart)",
                "${p.sleeveTrades} · ${Format.signedMoney(p.sleeveRealisedPnl, c)}",
                pnlColor(p.sleeveRealisedPnl),
            )
        }
        p.profitFactor?.let { LabelValue("Profit factor", Format.ratio(it)) }
        p.bestTrade?.let { LabelValue("Best trade", Format.signedMoney(it, c), pnlColor(it)) }
        p.worstTrade?.let { LabelValue("Worst trade", Format.signedMoney(it, c), pnlColor(it)) }
        LabelValue("Max drawdown", Format.percent(-p.maxDrawdown))
        p.sharpe?.let { LabelValue("Sharpe", Format.ratio(it)) }
        p.sortino?.let { LabelValue("Sortino", Format.ratio(it)) }
        if (p.exposure.isNotEmpty()) {
            Text("Exposure", style = MaterialTheme.typography.labelLarge)
            p.exposure.forEach { e -> LabelValue(e.symbol, "${Format.money(e.marketValue, c)} · ${Format.plainPercent(e.pctOfEquity)}") }
        }
    }
}

@Composable
private fun RiskCard(r: RiskStatus, c: String) {
    val b = r.circuitBreaker
    SectionCard("Risk") {
        LabelValue(
            "Circuit breaker",
            if (b.tripped) "Tripped" else "OK",
            if (b.tripped) MaterialTheme.colorScheme.error else null,
        )
        b.reason?.takeIf { b.tripped }?.let { Text(it, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall) }
        LabelValue("Today's loss", Format.plainPercent(b.dailyLossPct) + limitSuffix(r, "max_daily_loss_pct"))
        LabelValue("Drawdown", Format.plainPercent(b.drawdownPct) + limitSuffix(r, "max_drawdown_pct"))
        LabelValue("Orders last minute", r.ordersLastMinute.toString() + limitSuffix(r, "max_orders_per_minute"))
        LabelValue("Orders today", r.ordersToday.toString() + limitSuffix(r, "max_orders_per_day"))
        LabelValue("Gross exposure", Format.money(r.grossExposure, c))
        val shown = setOf("max_daily_loss_pct", "max_drawdown_pct", "max_orders_per_minute", "max_orders_per_day")
        r.limits.filterKeys { it !in shown }.forEach { (k, v) -> LabelValue(Insights.limitLabel(k), Format.limitValue(k, v)) }
        if (r.recentRejections.isNotEmpty()) {
            Text("Recently blocked", style = MaterialTheme.typography.labelLarge)
            r.recentRejections.take(5).forEach { rej ->
                Text(
                    "${Format.timestamp(rej.at)} · ${rej.side.uppercase()} ${Format.quantity(rej.quantity)} ${rej.symbol}: ${rej.reason}",
                    style = MaterialTheme.typography.bodySmall,
                )
            }
        }
    }
}

private fun limitSuffix(r: RiskStatus, key: String): String {
    val v = r.limits[key] as? JsonPrimitive ?: return ""
    if (v.doubleOrNull == null) return ""
    return " of " + Format.limitValue(key, v)
}

@Composable
private fun ExecutionCard(ex: com.devalfie.tradingai.data.ExecutionSummary, currency: String) {
    SectionCard("Execution quality (${ex.days ?: 30} days)") {
        fun bps(v: Double?) = v?.let { String.format(java.util.Locale.ROOT, "%+.1f bp", it) } ?: "-"
        Text("${ex.fills} fills over ${ex.orders} orders, ${Format.money(ex.notional, currency)} traded")
        Text("Slippage vs price at decision: ${bps(ex.avgSlippageBps)} (positive = cost)")
        Text("Average spread: ${bps(ex.avgSpreadBps)}" + (ex.limitFillShare?.let { " · ${Format.plainPercent(it)} filled by limit orders" } ?: ""))
        Text("Estimated cost ${Format.money(ex.costUsd, currency)} + commission ${Format.money(ex.commission, currency)}", style = MaterialTheme.typography.bodySmall)
    }
}
