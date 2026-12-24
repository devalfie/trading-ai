package com.devalfie.tradingai.ui

import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.Switch
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.setValue
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp

@Composable
fun PauseDialog(onConfirm: () -> Unit, onDismiss: () -> Unit) = AlertDialog(
    onDismissRequest = onDismiss,
    title = { Text("Pause trading?") },
    text = { Text("The engine stops placing new orders. Open positions, their stops and targets stay as they are.") },
    confirmButton = { Button(onClick = onConfirm) { Text("Pause") } },
    dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
)

/** Kill switch: the user must type KILL, then pass biometrics (asked for by the caller). */
@Composable
fun KillDialog(onConfirm: (String) -> Unit, onDismiss: () -> Unit) {
    var typed by remember { mutableStateOf("") }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Kill switch") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                Text("This pauses the engine and closes every open position at market price. Type KILL to confirm.")
                OutlinedTextField(
                    value = typed, onValueChange = { typed = it.take(8) }, label = { Text("Type KILL") }, singleLine = true,
                    keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters, autoCorrectEnabled = false),
                )
            }
        },
        confirmButton = {
            Button(
                onClick = { onConfirm(typed) },
                enabled = typed.trim() == "KILL",
                colors = ButtonDefaults.buttonColors(
                    containerColor = MaterialTheme.colorScheme.error,
                    contentColor = MaterialTheme.colorScheme.onError,
                ),
            ) { Text("Close everything") }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Cancel") } },
    )
}

/**
 * Add, replace or remove the optional tokens. Fields start empty (stored tokens are never
 * shown again); leaving a field empty keeps the current token, the Remove buttons delete it.
 */
@Composable
fun SettingsDialog(
    demo: Boolean,
    pairedAs: String?,
    alertsEnabled: Boolean,
    onAlerts: (Boolean) -> Unit,
    instantOn: Boolean = false,
    onInstant: ((Boolean) -> Unit)? = null,
    onTestPush: (() -> Unit)? = null,
    onDevices: () -> Unit,
    onRePair: () -> Unit,
    hasControls: Boolean,
    hasFunding: Boolean,
    onSave: (control: String?, funding: String?) -> Unit,
    onSignOut: () -> Unit,
    onDismiss: () -> Unit,
    appVersion: String = "",
    autoUpdateCheck: Boolean = true,
    onAutoUpdateCheck: (Boolean) -> Unit = {},
    onCheckUpdates: () -> Unit = {},
) {
    var control by remember { mutableStateOf("") }
    var funding by remember { mutableStateOf("") }
    AlertDialog(
        onDismissRequest = onDismiss,
        title = { Text("Settings") },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                if (demo) {
                    Text("Demo mode: controls and transfers work on made-up data only.")
                } else if (pairedAs != null) {
                    // One device token carries this phone's scopes; shared-token fields don't apply.
                    Text("Paired as $pairedAs. Controls: ${if (hasControls) "yes" else "no"} · Transfers: ${if (hasFunding) "yes" else "no"}")
                    OutlinedButton(onClick = onDevices) { Text("Paired devices") }
                    TextButton(onClick = onRePair) { Text("Pair again (new code)") }
                } else {
                    Text("Control token: ${if (hasControls) "stored" else "not set"} · Funding token: ${if (hasFunding) "stored" else "not set"}")
                    TokenField("Control token (pause, resume, kill)", control) { control = it }
                    if (hasControls) TextButton(onClick = { onSave("", null) }) { Text("Remove control token") }
                    TokenField("Funding token (deposit, withdraw)", funding) { funding = it }
                    if (hasFunding) TextButton(onClick = { onSave(null, "") }) { Text("Remove funding token") }
                    TextButton(onClick = onRePair) { Text("Switch to QR pairing") }
                }
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text("Phone alerts")
                        Text(
                            "Kill switch, breaker, fills, stops, money, and a summary after each US market day. " +
                                "Checked every 15 minutes; lock screen shows no details.",
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                    Switch(checked = alertsEnabled, onCheckedChange = onAlerts)
                }
                if (onInstant != null) {
                    Row(verticalAlignment = Alignment.CenterVertically) {
                        Column(Modifier.weight(1f)) {
                            Text("Instant alerts")
                            Text(
                                "Within seconds, via the ntfy app (no Google services). The server encrypts every alert to this phone.",
                                style = MaterialTheme.typography.bodySmall,
                            )
                        }
                        Switch(checked = instantOn, onCheckedChange = onInstant)
                    }
                    if (instantOn && onTestPush != null) TextButton(onClick = onTestPush) { Text("Send a test alert") }
                }
                Row(verticalAlignment = Alignment.CenterVertically) {
                    Column(Modifier.weight(1f)) {
                        Text("Check for updates daily")
                        Text(
                            "Version $appVersion. Looks at this app's GitHub releases; only installs updates signed with the same key.",
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                    Switch(checked = autoUpdateCheck, onCheckedChange = onAutoUpdateCheck)
                }
                TextButton(onClick = onCheckUpdates) { Text("Check for updates now") }
                OutlinedButton(onClick = onSignOut) { Text(if (demo) "Leave demo mode" else "Disconnect this phone") }
            }
        },
        confirmButton = {
            if (!demo && pairedAs == null) {
                Button(
                    onClick = { onSave(control.ifBlank { null }, funding.ifBlank { null }); onDismiss() },
                    enabled = control.isNotBlank() || funding.isNotBlank(),
                ) { Text("Save") }
            }
        },
        dismissButton = { TextButton(onClick = onDismiss) { Text("Close") } },
    )
}

@Composable
fun TokenField(label: String, value: String, onChange: (String) -> Unit) = OutlinedTextField(
    value = value, onValueChange = onChange, label = { Text(label) }, singleLine = true, modifier = Modifier.fillMaxWidth(),
    visualTransformation = PasswordVisualTransformation(),
    keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
)
