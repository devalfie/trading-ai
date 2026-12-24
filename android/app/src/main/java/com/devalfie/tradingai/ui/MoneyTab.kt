package com.devalfie.tradingai.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.RadioButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.FundingSummary
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.Insights
import com.devalfie.tradingai.data.Snapshot
import com.devalfie.tradingai.data.Transfer

const val ALPACA_URL = "https://app.alpaca.markets/"

/**
 * Alpaca's published fee for local-currency transfers: 1.5%, at most $40 (Brokerage Fee
 * Schedule revised 11 December 2026). Whether it applies depends on how the money is sent.
 */
fun localTransferFee(dollars: Double): Double = minOf(dollars * 0.015, 40.0)

@Composable
private fun AlpacaCard(onOpen: () -> Unit) {
    SectionCard("Moving real money") {
        Text("Deposits and withdrawals happen on Alpaca's own site. This app cannot move your money.")
        Text(
            "Sending pounds costs money: Alpaca's fee list shows 1.5% on local-currency transfers, in and " +
                "out, at most $40 each time. On $1,000 that is $15. A US dollar wire out is $35, and your " +
                "bank may charge too. Check the figure Alpaca shows before you confirm.",
            style = MaterialTheme.typography.bodySmall,
        )
        OutlinedButton(onClick = onOpen, modifier = Modifier.fillMaxWidth()) { Text("Open Alpaca") }
    }
}

fun LazyListScope.moneyItems(
    snapshot: Snapshot,
    hasFundingToken: Boolean,
    onDeposit: () -> Unit,
    onWithdraw: () -> Unit,
    onCancel: (String) -> Unit,
    onOpenAlpaca: () -> Unit,
) {
    item(key = "alpaca") { AlpacaCard(onOpenAlpaca) }
    val f = snapshot.funding ?: return
    val canMove = hasFundingToken && f.transfersEnabled
    item(key = "funding-summary") { FundingCard(f, canMove, hasFundingToken, onDeposit, onWithdraw) }
    if (f.accounts.isNotEmpty()) {
        item(key = "funding-accounts") {
            SectionCard("Bank accounts") {
                f.accounts.forEach { a ->
                    val note = if (Insights.withdrawalsAllowed(a)) "" else " · withdrawals from ${Format.timestamp(a.withdrawalsAllowedFrom)}"
                    Text("${a.label} •••• ${a.last4}$note", style = MaterialTheme.typography.bodyMedium)
                }
            }
        }
    }
    item(key = "transfers-title") { Text("Transfers", style = MaterialTheme.typography.titleMedium) }
    if (snapshot.transfers.isEmpty()) item { Text("No transfers yet.") }
    items(snapshot.transfers, key = { "tr-" + it.transferId }) { t ->
        TransferRow(t, f, canCancel = canMove && t.status !in Insights.TERMINAL_TRANSFER, onCancel = { onCancel(t.transferId) })
    }
}

@Composable
private fun FundingCard(f: FundingSummary, canMove: Boolean, hasToken: Boolean, onDeposit: () -> Unit, onWithdraw: () -> Unit) {
    val c = f.currency
    SectionCard(if (f.provider == "simulated") "Practice money" else "Money") {
        if (f.provider == "simulated") {
            Text("Deposits and withdrawals here are pretend: no real money moves.", style = MaterialTheme.typography.bodySmall)
        }
        LabelValue("Available to withdraw", Format.money(f.availableToWithdraw, c))
        LabelValue("Net deposited", Format.money(f.netDeposited, c))
        if (f.pendingDeposits != 0.0) LabelValue("Deposits on the way", Format.money(f.pendingDeposits, c))
        if (f.pendingWithdrawals != 0.0) LabelValue("Withdrawals on the way", Format.money(f.pendingWithdrawals, c))
        LabelValue("Withdrawn today", Format.money(f.withdrawnToday, c))
        f.limits.forEach { (k, v) -> LabelValue(Insights.limitLabel(k), Format.limitValue(k, v)) }
        if (f.provider == "manual") {
            Text(
                "Deposit and Withdraw here only keep a note of what you do on Alpaca.",
                style = MaterialTheme.typography.bodySmall,
            )
        }
        when {
            canMove -> Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                Button(onClick = onDeposit, modifier = Modifier.weight(1f)) { Text("Deposit") }
                OutlinedButton(onClick = onWithdraw, modifier = Modifier.weight(1f)) { Text("Withdraw") }
            }
            !f.transfersEnabled -> Text("Transfers are switched off on the server.", style = MaterialTheme.typography.bodySmall)
            !hasToken -> Text(
                "To deposit or withdraw from this phone, add the funding token in Settings.",
                style = MaterialTheme.typography.bodySmall,
            )
        }
    }
}

@Composable
private fun TransferRow(t: Transfer, f: FundingSummary, canCancel: Boolean, onCancel: () -> Unit) {
    val account = f.accounts.firstOrNull { it.accountId == t.bankAccountId }
    SectionCard {
        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.SpaceBetween) {
            Text(
                (if (t.external) "Outside the app: " else "") +
                    (if (t.direction == "deposit") "Deposit " else "Withdrawal ") + Format.money(t.amount, t.currency),
                fontWeight = FontWeight.SemiBold,
            )
            Text(
                Insights.transferStatusLabel(t.status),
                color = if (t.status == "failed") MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.onSurface,
            )
        }
        LabelValue(
            "Account",
            when {
                t.external -> "Seen at the broker, not requested here"
                account != null -> "${account.label} •••• ${account.last4}"
                else -> t.bankAccountId
            },
        )
        Insights.settlementLabel(t)?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
        LabelValue("Requested", Format.timestamp(t.createdAt))
        t.failureReason?.let { Text(it, color = MaterialTheme.colorScheme.error, style = MaterialTheme.typography.bodySmall) }
        if (canCancel) TextButton(onClick = onCancel) { Text("Cancel transfer") }
    }
}

/**
 * The transfer flow as one dialog that changes with each step. Biometrics are asked for by
 * the [onAuthenticate] callback as soon as the server has accepted the request.
 */
@Composable
fun TransferDialog(
    flow: TransferFlow,
    funding: FundingSummary?,
    onAmount: (String) -> Unit,
    onAccount: (String) -> Unit,
    onSubmit: () -> Unit,
    onAuthenticate: (onSuccess: () -> Unit, onError: (String) -> Unit) -> Unit,
    onBiometricPassed: () -> Unit,
    onBiometricFailed: (String) -> Unit,
    onConfirmTyped: (String) -> Unit,
    onConfirm: () -> Unit,
    onOpenManual: (String) -> Unit,
    onDismiss: () -> Unit,
) {
    val currency = funding?.currency ?: "USD"
    val verb = if (flow.direction == "deposit") "Deposit" else "Withdraw"
    when (flow) {
        is TransferFlow.Entering -> AlertDialog(
            onDismissRequest = { if (!flow.busy) onDismiss() },
            title = { Text(verb) },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    if (flow.direction == "withdrawal" && funding != null) {
                        Text("Available: ${Format.money(funding.availableToWithdraw, currency)}")
                    }
                    OutlinedTextField(
                        value = flow.amount, onValueChange = onAmount, label = { Text("Amount ($currency)") },
                        singleLine = true, enabled = !flow.busy,
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
                    )
                    Text(if (flow.direction == "deposit") "From" else "To", style = MaterialTheme.typography.labelLarge)
                    funding?.accounts.orEmpty().forEach { a ->
                        val allowed = flow.direction == "deposit" || Insights.withdrawalsAllowed(a)
                        Row(
                            Modifier.fillMaxWidth().selectable(
                                selected = flow.accountId == a.accountId,
                                enabled = allowed && !flow.busy,
                                onClick = { onAccount(a.accountId) },
                            ),
                            verticalAlignment = Alignment.CenterVertically,
                        ) {
                            RadioButton(selected = flow.accountId == a.accountId, onClick = null, enabled = allowed)
                            Column {
                                Text("${a.label} •••• ${a.last4}")
                                if (!allowed) {
                                    Text(
                                        "New account: withdrawals from ${Format.timestamp(a.withdrawalsAllowedFrom)}",
                                        style = MaterialTheme.typography.bodySmall,
                                    )
                                }
                            }
                        }
                    }
                    flow.error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                }
            },
            confirmButton = {
                Button(onClick = onSubmit, enabled = !flow.busy && flow.amount.isNotBlank() && flow.accountId != null) {
                    if (flow.busy) CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp) else Text("Continue")
                }
            },
            dismissButton = { TextButton(onClick = onDismiss, enabled = !flow.busy) { Text("Cancel") } },
        )

        is TransferFlow.AwaitingBiometric -> {
            LaunchedEffect(flow.created.transfer.transferId) {
                onAuthenticate(onBiometricPassed, onBiometricFailed)
            }
            AlertDialog(
                onDismissRequest = {},
                title = { Text("Confirm it's you") },
                text = { Text("Use your fingerprint, face or PIN to approve this ${verb.lowercase()} of ${Format.money(flow.created.transfer.amount, currency)}.") },
                confirmButton = { TextButton(onClick = { onAuthenticate(onBiometricPassed, onBiometricFailed) }) { Text("Try again") } },
                dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
            )
        }

        is TransferFlow.ConfirmAmount -> AlertDialog(
            onDismissRequest = {},
            title = { Text("Type the amount again") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                    Text("To make sure nothing was mistyped, enter the ${verb.lowercase()} amount once more. Wrong amounts are refused, and 5 wrong tries cancel the transfer.")
                    OutlinedTextField(
                        value = flow.typed, onValueChange = onConfirmTyped, label = { Text("Amount ($currency)") },
                        singleLine = true, enabled = !flow.busy,
                        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Decimal),
                    )
                    flow.error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
                }
            },
            confirmButton = {
                Button(onClick = onConfirm, enabled = !flow.busy && flow.typed.isNotBlank()) {
                    if (flow.busy) CircularProgressIndicator(Modifier.size(18.dp), strokeWidth = 2.dp) else Text("Confirm")
                }
            },
            dismissButton = { TextButton(onClick = onDismiss, enabled = !flow.busy) { Text("Cancel") } },
        )

        is TransferFlow.Done -> AlertDialog(
            onDismissRequest = onDismiss,
            title = { Text(if (flow.manualUrl != null) "One more step" else "Done") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text("$verb of ${Format.money(flow.transfer.amount, flow.transfer.currency)}: ${Insights.transferStatusLabel(flow.transfer.status).lowercase()}.")
                    if (flow.manualUrl != null) {
                        Text("This server records transfers but can't move the money itself. Finish it in your broker's dashboard; the transfer settles here once the server operator marks it done.")
                    }
                }
            },
            confirmButton = {
                val url = flow.manualUrl
                if (url != null) {
                    Button(onClick = { onOpenManual(url); onDismiss() }) { Text("Open broker") }
                } else {
                    Button(onClick = onDismiss) { Text("OK") }
                }
            },
            dismissButton = if (flow.manualUrl != null) ({ TextButton(onClick = onDismiss) { Text("Later") } }) else null,
        )
    }
}
