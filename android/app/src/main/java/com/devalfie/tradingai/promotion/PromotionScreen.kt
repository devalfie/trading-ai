package com.devalfie.tradingai.promotion

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.ui.SectionCard

/** The promotion screen's state (null in UiState = closed). */
data class PromotionUi(
    val strategies: List<StrategyDto>? = null,
    val loading: Boolean = true,
    val error: String? = null,
    /** Gate details of the strategy being looked at. */
    val detail: GatesDto? = null,
    val busy: Boolean = false,
    /** True when the server doesn't offer promotion gates yet (404). */
    val unavailable: Boolean = false,
)

@Composable
fun PromotionScreen(
    ui: PromotionUi,
    canApprove: Boolean,
    onOpen: (String) -> Unit,
    onBack: () -> Unit,
    onRequest: (String) -> Unit,
    onApprove: (StrategyDto, PromotionRequestDto) -> Unit,
    onReject: (StrategyDto, PromotionRequestDto) -> Unit,
    onRetry: () -> Unit,
) {
    LazyColumn(Modifier.fillMaxSize(), contentPadding = PaddingValues(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        val detail = ui.detail
        val strategy = detail?.let { d -> ui.strategies?.firstOrNull { it.id == d.strategyId } }
        if (detail != null && strategy != null) {
            item { TextButton(onClick = onBack) { Text("All strategies") } }
            item { StrategyHeader(strategy) }
            item {
                SectionCard("Gates for ${stageLabel(detail.nextStage)}") {
                    if (detail.nextStage == null) Text("This is the last stage.")
                    detail.gates.forEach { g ->
                        Row(Modifier.fillMaxWidth()) {
                            Text(if (g.passed) "✓ " else "✗ ", color = if (g.passed) MaterialTheme.colorScheme.primary else MaterialTheme.colorScheme.error)
                            Column {
                                Text(g.label, fontWeight = FontWeight.SemiBold)
                                Text(PromotionText.gateLine(g), style = MaterialTheme.typography.bodySmall)
                                g.note?.let { Text(it, style = MaterialTheme.typography.bodySmall) }
                            }
                        }
                    }
                }
            }
            item { Actions(strategy, detail, canApprove && !ui.busy, onRequest, onApprove, onReject) }
        } else {
            item {
                Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                    Text("Strategies", style = MaterialTheme.typography.titleLarge)
                    Text(
                        "Each strategy earns its way from research to shadow, paper and live trading by passing gates " +
                            "on its real record. Every step up needs your approval here; live steps also need you to type LIVE.",
                        style = MaterialTheme.typography.bodyMedium,
                    )
                }
            }
            when {
                ui.loading && ui.strategies == null -> item { CircularProgressIndicator() }
                ui.unavailable -> item { Text("This server doesn't track strategy stages yet.") }
                ui.strategies == null -> item {
                    Column {
                        Text(ui.error ?: "Couldn't load the strategies.")
                        TextButton(onClick = onRetry) { Text("Try again") }
                    }
                }
                else -> items(ui.strategies, key = { it.id }) { s ->
                    SectionCard {
                        StrategyHeader(s)
                        TextButton(onClick = { onOpen(s.id) }) { Text("See gates") }
                    }
                }
            }
        }
        ui.error?.takeIf { ui.strategies != null }?.let { item { Text(it, color = MaterialTheme.colorScheme.error) } }
    }
}

@Composable
private fun StrategyHeader(s: StrategyDto) {
    Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Text(s.name, style = MaterialTheme.typography.titleMedium, fontWeight = FontWeight.SemiBold)
        Text(STAGES.joinToString("  ›  ") { if (it == s.stage) "[${stageLabel(it)}]" else stageLabel(it) }, style = MaterialTheme.typography.bodySmall)
        Text(
            "Now: ${s.stageLabel ?: stageLabel(s.stage)}" + (s.capitalCap?.let { " · up to ${(it * 100).toInt()}% of the account" } ?: ""),
        )
        if (!s.configured) Text("Not in the running configuration.", style = MaterialTheme.typography.bodySmall)
        PromotionText.progress(s)?.let { Text("$it for ${stageLabel(s.nextStage)}", style = MaterialTheme.typography.bodySmall) }
        s.request?.takeIf { it.status == "pending" }?.let {
            Text("Waiting for your approval: ${stageLabel(it.fromStage)} → ${stageLabel(it.toStage)}", color = MaterialTheme.colorScheme.error)
        }
    }
}

@Composable
private fun Actions(
    s: StrategyDto,
    detail: GatesDto,
    enabled: Boolean,
    onRequest: (String) -> Unit,
    onApprove: (StrategyDto, PromotionRequestDto) -> Unit,
    onReject: (StrategyDto, PromotionRequestDto) -> Unit,
) {
    val pending = s.request?.takeIf { it.status == "pending" }
    Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
        when {
            pending != null -> {
                Button(
                    onClick = { onApprove(s, pending) }, enabled = enabled, modifier = Modifier.fillMaxWidth(),
                    colors = if (isLive(pending.toStage)) ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error) else ButtonDefaults.buttonColors(),
                ) { Text("Approve step up to ${stageLabel(pending.toStage)}") }
                OutlinedButton(onClick = { onReject(s, pending) }, enabled = enabled, modifier = Modifier.fillMaxWidth()) { Text("Reject") }
            }
            detail.ready && detail.nextStage != null ->
                Button(onClick = { onRequest(s.id) }, enabled = enabled, modifier = Modifier.fillMaxWidth()) {
                    Text("Ask to step up to ${stageLabel(detail.nextStage)}")
                }
            detail.nextStage != null -> Text("Not every gate has passed yet, so it can't step up.", style = MaterialTheme.typography.bodySmall)
        }
        if (!enabled && pending != null) Text("Approving needs the control permission.", style = MaterialTheme.typography.bodySmall)
    }
}

/** Live steps: type LIVE (or LIVE FULL) before the fingerprint prompt. */
@Composable
fun LiveConfirmDialog(request: PromotionRequestDto, strategyName: String, onConfirm: () -> Unit, onDismiss: () -> Unit) {
    val word = PromotionText.liveConfirmWord(request.toStage)
    var typed by remember { mutableStateOf("") }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Trade real money?") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text("$strategyName will trade with real money at ${stageLabel(request.toStage)}. Type $word to continue.")
                OutlinedTextField(
                    value = typed, onValueChange = { typed = it.take(12) }, singleLine = true, label = { Text("Type $word") },
                    keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters, autoCorrectEnabled = false),
                )
            }
        },
        confirmButton = {
            Button(onClick = onConfirm, enabled = typed.trim() == word) { Text("Continue") }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}
