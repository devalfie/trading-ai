package com.devalfie.tradingai.ui

import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.text.font.FontWeight
import com.devalfie.tradingai.data.AccountSummary
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.Insights
import com.devalfie.tradingai.data.RealMoneyDto
import com.devalfie.tradingai.data.Snapshot
import com.devalfie.tradingai.ui.theme.pnlColor

/**
 * The top of the home screen. "Nothing needs you" is only said when the server was asked and
 * everything loaded: silence from an old server or a saved copy is not good news.
 */
@Composable
fun NeedsYouCard(snapshot: Snapshot, live: Boolean) {
    val notices = snapshot.notices?.notices.orEmpty()
    val stopped = Insights.banner(snapshot.status, snapshot.risk) != null // already shown above
    when {
        notices.isNotEmpty() -> SectionCard("Worth a look", container = MaterialTheme.colorScheme.secondaryContainer) {
            notices.forEach { n ->
                Text(n.title, fontWeight = FontWeight.SemiBold)
                Text(n.detail, style = MaterialTheme.typography.bodySmall)
            }
        }
        live && !stopped && snapshot.notices != null && snapshot.status != null && snapshot.warnings.isEmpty() ->
            SectionCard { Text("Nothing needs you right now.", style = MaterialTheme.typography.titleMedium) }
    }
}

/** What I have and what it did, first. The rest is one tap away. */
@Composable
fun AccountCard(account: AccountSummary, openPositions: Int) {
    val c = account.currency
    val pounds = account.gbp
    var more by rememberSaveable { mutableStateOf(false) }
    SectionCard {
        Text("What you have", style = MaterialTheme.typography.labelLarge)
        Text(Format.money(account.equity, c), style = MaterialTheme.typography.headlineMedium, fontWeight = FontWeight.SemiBold)
        pounds?.let { Text("About ${Format.money(it.equity, "GBP")}", style = MaterialTheme.typography.titleMedium) }
        Text(
            "Today ${Format.signedMoney(account.dailyPnl, c)}",
            style = MaterialTheme.typography.titleMedium,
            color = pnlColor(account.dailyPnl),
        )
        Text(
            if (account.mode == "live") "Real money" else "Practice money: no real cash is at risk.",
            style = MaterialTheme.typography.bodySmall,
        )
        account.weeklyPnl?.let { LabelValue("This week", Format.signedMoney(it, c), pnlColor(it)) }
        LabelValue(
            "Since the start",
            Format.signedMoney(account.totalPnl, c) + (pounds?.let { " (about ${Format.signedMoney(it.totalPnl, "GBP")})" } ?: ""),
            pnlColor(account.totalPnl),
        )
        LabelValue("Cash not invested", Format.money(account.cash, c) + (pounds?.let { " (about ${Format.money(it.cash, "GBP")})" } ?: ""))
        LabelValue("Open positions", openPositions.toString())
        if (more) {
            LabelValue("Buying power", Format.money(account.buyingPower, c))
            account.unrealisedPnl?.let { LabelValue("Gain or loss not yet sold", Format.signedMoney(it, c), pnlColor(it)) }
            LabelValue("Below its highest point", Format.percent(-account.currentDrawdown))
            account.maxDrawdown?.let { LabelValue("Worst fall so far", Format.percent(-it)) }
        }
        pounds?.let {
            Text(
                "Pounds at ${String.format(java.util.Locale.ROOT, "$%.4f", it.rate)} to £1, the rate on ${Format.date(it.rateDate)}.",
                style = MaterialTheme.typography.bodySmall,
            )
        }
        Text("As of ${Format.timestamp(account.asOf)}", style = MaterialTheme.typography.bodySmall)
        TextButton(onClick = { more = !more }) { Text(if (more) "Fewer numbers" else "More numbers") }
    }
}

@Composable
fun RealMoneyCard(real: RealMoneyDto) {
    SectionCard(if (real.locked) "Real money is locked" else "Real money: the test record passes") {
        if (real.locked) {
            Text("The engine cannot risk real money until its practice record proves itself. Still missing:")
            real.reasons.forEach { Text("• $it", style = MaterialTheme.typography.bodySmall) }
        } else {
            Text("Switching to real money is still a step you take yourself on the server.")
        }
    }
}
