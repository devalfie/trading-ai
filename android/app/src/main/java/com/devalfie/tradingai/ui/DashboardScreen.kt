package com.devalfie.tradingai.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.material3.Card
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.AccountSummary
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.PositionDto
import com.devalfie.tradingai.data.TradeDto
import com.devalfie.tradingai.ui.theme.pnlColor

private enum class Tab(val label: String) { Overview("Overview"), Positions("Positions"), Trades("Trades") }

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun DashboardScreen(state: UiState, onRefresh: () -> Unit, onSignOut: () -> Unit) {
    var tab by rememberSaveable { mutableIntStateOf(0) }
    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(if (state.demo) "Trading AI · demo data" else "Trading AI") },
                actions = { SignOutButton(onSignOut) },
            )
        },
        bottomBar = {
            NavigationBar {
                Tab.entries.forEachIndexed { i, t ->
                    NavigationBarItem(selected = tab == i, onClick = { tab = i }, icon = {}, label = { Text(t.label) })
                }
            }
        },
    ) { padding ->
        PullToRefreshBox(
            isRefreshing = state.loading,
            onRefresh = onRefresh,
            modifier = Modifier.fillMaxSize().padding(padding),
        ) {
            val snapshot = state.snapshot
            val currency = snapshot?.account?.currency ?: "USD"
            LazyColumn(
                Modifier.fillMaxSize(),
                contentPadding = androidx.compose.foundation.layout.PaddingValues(16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                state.error?.let { err ->
                    item {
                        Card(Modifier.fillMaxWidth()) {
                            Column(Modifier.padding(16.dp)) {
                                Text(err, color = MaterialTheme.colorScheme.error)
                                TextButton(onClick = onRefresh) { Text("Try again") }
                            }
                        }
                    }
                }
                if (snapshot == null) {
                    if (!state.loading && state.error == null) item { Text("No data yet. Pull down to refresh.") }
                    return@LazyColumn
                }
                when (Tab.entries[tab]) {
                    Tab.Overview -> item { OverviewCard(snapshot.account, snapshot.positions.size) }
                    Tab.Positions -> {
                        if (snapshot.positions.isEmpty()) item { Text("No open positions.") }
                        items(snapshot.positions, key = { it.symbol + it.side }) { PositionRow(it, currency) }
                    }
                    Tab.Trades -> {
                        if (snapshot.trades.isEmpty()) item { Text("No closed trades yet.") }
                        items(snapshot.trades, key = { it.tradeId }) { TradeRow(it, currency) }
                    }
                }
            }
        }
    }
}

@Composable
private fun OverviewCard(account: AccountSummary, openPositions: Int) {
    val c = account.currency
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(8.dp)) {
            Text("Equity", style = MaterialTheme.typography.labelLarge)
            Text(Format.money(account.equity, c), style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.SemiBold)
            Text(
                "Today ${Format.signedMoney(account.dailyPnl, c)}",
                color = pnlColor(account.dailyPnl),
            )
            LabelValue("Cash", Format.money(account.cash, c))
            LabelValue("Buying power", Format.money(account.buyingPower, c))
            LabelValue("Total P&L", Format.signedMoney(account.totalPnl, c), pnlColor(account.totalPnl))
            LabelValue("Drawdown from peak", Format.percent(-account.currentDrawdown))
            LabelValue("Open positions", openPositions.toString())
            LabelValue("Mode", account.mode.replaceFirstChar { it.uppercase() })
            Text("As of ${Format.timestamp(account.asOf)}", style = MaterialTheme.typography.bodySmall)
        }
    }
}

@Composable
private fun PositionRow(p: PositionDto, currency: String) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text("${p.symbol} · ${if (p.side == "sell") "Short" else "Long"} ${Format.quantity(p.quantity)}", fontWeight = FontWeight.SemiBold)
                Text(Format.signedMoney(p.unrealisedPnl, currency), color = pnlColor(p.unrealisedPnl))
            }
            LabelValue("Entry", Format.money(p.avgEntryPrice, currency))
            p.lastPrice?.let { LabelValue("Last", Format.money(it, currency)) }
            LabelValue("Value", Format.money(p.marketValue, currency))
            if (p.stopLoss != null || p.takeProfit != null) {
                LabelValue(
                    "Stop / target",
                    "${p.stopLoss?.let { Format.money(it, currency) } ?: "—"} / ${p.takeProfit?.let { Format.money(it, currency) } ?: "—"}",
                )
            }
        }
    }
}

@Composable
private fun TradeRow(t: TradeDto, currency: String) {
    Card(Modifier.fillMaxWidth()) {
        Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
                Text("${t.symbol} · ${if (t.side == "sell") "Short" else "Long"} ${Format.quantity(t.quantity)}", fontWeight = FontWeight.SemiBold)
                Text("${Format.signedMoney(t.netPnl, currency)} (${Format.percent(t.pnlPct)})", color = pnlColor(t.netPnl))
            }
            LabelValue("In / out", "${Format.money(t.entryPrice, currency)} → ${Format.money(t.exitPrice, currency)}")
            LabelValue("Closed", Format.timestamp(t.exitTime))
            t.strategy?.let { LabelValue("Strategy", it) }
        }
    }
}

@Composable
private fun LabelValue(label: String, value: String, color: androidx.compose.ui.graphics.Color? = null) {
    Box(Modifier.fillMaxWidth()) {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text(label, style = MaterialTheme.typography.bodyMedium, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Text(value, style = MaterialTheme.typography.bodyMedium, color = color ?: MaterialTheme.colorScheme.onSurface)
        }
    }
}
