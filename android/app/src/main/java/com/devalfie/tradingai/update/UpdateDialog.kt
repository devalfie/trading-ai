package com.devalfie.tradingai.update

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.ui.Modifier
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.Format

/** The in-app update flow: check → details → (permission) → download + verify → system installer. */
@Composable
fun UpdateDialog(
    state: UpdateUi,
    currentVersion: String,
    onInstall: () -> Unit,
    onOpenPermission: () -> Unit,
    onDismiss: () -> Unit,
) {
    val busy = state is UpdateUi.Checking || state is UpdateUi.Downloading
    AlertDialog(
        onDismissRequest = { if (!busy) onDismiss() },
        title = {
            Text(
                when (state) {
                    is UpdateUi.Available, is UpdateUi.NeedsPermission, is UpdateUi.Downloading -> "Update available"
                    UpdateUi.UpToDate -> "Up to date"
                    else -> "App updates"
                },
            )
        },
        text = {
            Column(verticalArrangement = Arrangement.spacedBy(12.dp)) {
                when (state) {
                    UpdateUi.Checking -> {
                        Text("Checking GitHub for a newer signed release…")
                        LinearProgressIndicator(Modifier.fillMaxWidth())
                    }
                    UpdateUi.UpToDate -> Text("You have the latest version ($currentVersion).")
                    is UpdateUi.Available -> Details(state.manifest, currentVersion)
                    is UpdateUi.NeedsPermission -> {
                        Details(state.manifest, currentVersion)
                        Text(
                            "Android needs your one-time permission for Trading AI to install its own updates. " +
                                "Turn on \"Allow from this source\", come back, then tap Install again.",
                        )
                    }
                    is UpdateUi.Downloading -> {
                        Text("Downloading ${state.manifest.versionName} and checking its signature…")
                        LinearProgressIndicator(progress = { state.progress.coerceIn(0f, 1f) }, modifier = Modifier.fillMaxWidth())
                    }
                    UpdateUi.Installing -> Text("Verified. Android will ask you to confirm the update; the app restarts afterwards.")
                    is UpdateUi.Blocked -> Text(state.reason)
                    is UpdateUi.Failed -> Text(state.message, color = MaterialTheme.colorScheme.error)
                }
            }
        },
        confirmButton = {
            when (state) {
                is UpdateUi.Available -> Button(onClick = onInstall) { Text("Install") }
                is UpdateUi.NeedsPermission -> Column {
                    Button(onClick = onOpenPermission) { Text("Open setting") }
                    TextButton(onClick = onInstall) { Text("Install") }
                }
                else -> Unit
            }
        },
        dismissButton = { if (!busy) TextButton(onClick = onDismiss) { Text("Close") } },
    )
}

@Composable
private fun Details(manifest: UpdateManifest, currentVersion: String) {
    Text("Version ${manifest.versionName} (you have $currentVersion), ${Format.bytes(manifest.apkSize)}.")
    if (manifest.notes.isNotBlank()) Text(manifest.notes.take(600), style = MaterialTheme.typography.bodySmall)
    Text(
        "Signed with the same key as this app. It is checked again after download, before Android installs it.",
        style = MaterialTheme.typography.bodySmall,
    )
}
