package com.devalfie.tradingai.controls

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.ui.SectionCard

/** The limits screen's state (null in UiState = closed). */
data class LimitsUi(
    val data: LimitsDto? = null,
    val loading: Boolean = true,
    val error: String? = null,
    /** Field being edited, if any. */
    val editing: String? = null,
    val busy: Boolean = false,
)

/**
 * Hard limits from the phone. Everyone with the read scope sees them; changing needs the
 * control scope. Lower is always safer: tightening applies at once, loosening needs a
 * fingerprint and waits on the server (an hour by default), with a Cancel until then.
 */
@Composable
fun LimitsScreen(
    ui: LimitsUi,
    canChange: Boolean,
    currency: String,
    onEdit: (String?) -> Unit,
    onCancelPending: (String) -> Unit,
    onRetry: () -> Unit,
) {
    LazyColumn(
        Modifier.fillMaxSize(),
        contentPadding = androidx.compose.foundation.layout.PaddingValues(16.dp),
        verticalArrangement = Arrangement.spacedBy(12.dp),
    ) {
        item {
            Column(verticalArrangement = Arrangement.spacedBy(6.dp)) {
                Text("Trading limits", style = MaterialTheme.typography.titleLarge)
                val delay = ui.data?.loosenDelayMinutes ?: 60
                Text(
                    if (canChange) {
                        "Lowering a limit works straight away. Raising one needs your fingerprint and waits " +
                            "$delay minutes, so you can cancel it. The server's settings file sets the maximum."
                    } else {
                        "Pair this phone with the control permission to change these."
                    },
                    style = MaterialTheme.typography.bodyMedium,
                )
            }
        }
        when {
            ui.loading && ui.data == null -> item { CircularProgressIndicator() }
            ui.data == null -> item {
                Column {
                    Text(ui.error ?: "This server doesn't offer adjustable limits yet.")
                    TextButton(onClick = onRetry) { Text("Try again") }
                }
            }
            else -> items(ui.data.limits, key = { it.field }) { limit ->
                LimitCard(limit, canChange && !ui.busy, currency, onEdit = { onEdit(limit.field) }, onCancelPending = { onCancelPending(limit.field) })
            }
        }
        ui.error?.takeIf { ui.data != null }?.let { err ->
            item { Text(err, color = MaterialTheme.colorScheme.error) }
        }
    }
}

@Composable
private fun LimitCard(limit: LimitDto, enabled: Boolean, currency: String, onEdit: () -> Unit, onCancelPending: () -> Unit) {
    SectionCard(limit.label) {
        Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
            Column(Modifier.weight(1f)) {
                Text(LimitRules.display(limit, currency = currency), style = MaterialTheme.typography.headlineSmall)
                Text("Maximum ${LimitRules.display(limit, limit.ceiling, currency)}", style = MaterialTheme.typography.bodySmall)
            }
            if (enabled) TextButton(onClick = onEdit) { Text("Change") }
        }
        if (limit.description.isNotBlank()) Text(limit.description, style = MaterialTheme.typography.bodySmall)
        limit.pending?.let { p ->
            Text(
                "Rising to ${LimitRules.display(limit, p.value, currency)} ${LimitRules.pendingLabel(p.effectiveAt)}.",
                color = MaterialTheme.colorScheme.error,
            )
            if (enabled) TextButton(onClick = onCancelPending) { Text("Cancel the increase") }
        }
    }
}

/** Edit one limit. [onSubmit] gets the parsed value and whether it loosens (caller asks for biometrics). */
@Composable
fun EditLimitDialog(limit: LimitDto, delayMinutes: Int, currency: String, onSubmit: (Double, ChangeKind) -> Unit, onDismiss: () -> Unit) {
    var text by remember(limit.field) { mutableStateOf(LimitRules.editText(limit)) }
    val parsed = LimitRules.parse(limit, text)
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text(limit.label) },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(10.dp)) {
                Text("Now ${LimitRules.display(limit, currency = currency)}, maximum ${LimitRules.display(limit, limit.ceiling, currency)}.")
                OutlinedTextField(
                    value = text, onValueChange = { text = it.take(16) }, singleLine = true,
                    label = { Text(if (limit.unit == "ratio") "New value (%)" else "New value") },
                    keyboardOptions = KeyboardOptions(keyboardType = if (limit.unit == "count") KeyboardType.Number else KeyboardType.Decimal),
                )
                when (parsed) {
                    is ParsedLimit.Invalid -> Text(parsed.reason, color = MaterialTheme.colorScheme.error)
                    is ParsedLimit.Ok -> Text(
                        when (parsed.kind) {
                            ChangeKind.Tighten -> "Safer. Takes effect straight away."
                            ChangeKind.Loosen -> "Riskier. Needs your fingerprint, then takes effect in $delayMinutes minutes unless you cancel."
                            ChangeKind.Unchanged -> "That's the current value."
                        },
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            }
        },
        confirmButton = {
            val ok = parsed as? ParsedLimit.Ok
            Button(onClick = { ok?.let { onSubmit(it.value, it.kind) } }, enabled = ok != null && ok.kind != ChangeKind.Unchanged) {
                Text(if (ok?.kind == ChangeKind.Loosen) "Raise" else "Lower")
            }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
        modifier = Modifier.padding(0.dp),
    )
}
