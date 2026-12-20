package com.devalfie.tradingai.pairing

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.AlertDialog
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.Card
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardCapitalization
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.data.ApiException
import kotlinx.coroutines.launch
import java.io.IOException

/** Readable message for a failed pairing call. */
fun pairingError(e: Throwable): String = when {
    e is ApiException && e.status == 401 -> "That code was already used or has expired. Run `trading-ai pair` again for a new one."
    e is ApiException && e.status == 429 -> "Too many wrong codes. Wait ${e.retryAfterSeconds ?: 60} seconds and try again."
    e is ApiException -> e.message ?: "The server refused the code."
    e is javax.net.ssl.SSLPeerUnverifiedException -> "The server's certificate doesn't match the pins in the QR code. Not paired."
    e is IOException -> "Couldn't reach the server: ${e.message ?: "network error"}"
    else -> e.message ?: "Pairing failed."
}

/**
 * Pair this phone. [initialLink] comes from a scanned QR code or a `tradingai://pair` deep link
 * (the phone's own camera app opens those); without one, the user types the server address
 * and the code printed under the QR. [onScan] opens a QR scanner if the app has one (null hides
 * the button). The user always sees the server's host and confirms before the code is spent.
 */
@Composable
fun PairingScreen(
    onPaired: (PairedDevice) -> Unit,
    onCancel: () -> Unit,
    initialLink: String? = null,
    onScan: (() -> Unit)? = null,
    client: PairingClient = remember { PairingClient() },
) {
    var url by remember { mutableStateOf("https://") }
    var code by remember { mutableStateOf("") }
    var pending by remember { mutableStateOf<PairingLink?>(null) }
    var busy by remember { mutableStateOf(false) }
    var error by remember { mutableStateOf<String?>(null) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(initialLink) {
        if (initialLink != null) {
            runCatching { PairingLink.parse(initialLink) }
                .onSuccess { pending = it; error = null }
                .onFailure { error = it.message }
        }
    }

    Column(
        Modifier.fillMaxWidth().verticalScroll(rememberScrollState()).padding(24.dp),
        verticalArrangement = Arrangement.spacedBy(16.dp),
    ) {
        Text("Pair this phone", style = MaterialTheme.typography.headlineSmall)
        Text("On the server run:  trading-ai pair --name \"My phone\"  and scan the QR code it prints.")
        if (onScan != null) {
            Button(onClick = onScan, modifier = Modifier.fillMaxWidth(), enabled = !busy) { Text("Scan QR code") }
            Text("Or type it in:", style = MaterialTheme.typography.labelLarge)
        }
        OutlinedTextField(
            value = url, onValueChange = { url = it.trim() }, label = { Text("Server address") }, singleLine = true,
            modifier = Modifier.fillMaxWidth(),
            keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri, autoCorrectEnabled = false),
        )
        OutlinedTextField(
            value = code, onValueChange = { code = it.take(16) }, label = { Text("Code (ABCDE-12345)") }, singleLine = true,
            modifier = Modifier.fillMaxWidth(),
            keyboardOptions = KeyboardOptions(capitalization = KeyboardCapitalization.Characters, autoCorrectEnabled = false),
        )
        error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
        Row(horizontalArrangement = Arrangement.spacedBy(12.dp)) {
            OutlinedButton(onClick = onCancel, enabled = !busy) { Text("Cancel") }
            Button(
                onClick = {
                    runCatching { PairingLink.manual(url, code) }
                        .onSuccess { pending = it; error = null }
                        .onFailure { error = it.message }
                },
                enabled = !busy && code.isNotBlank(),
            ) { Text("Continue") }
        }
        if (busy) CircularProgressIndicator()
    }

    pending?.let { link ->
        AlertDialog(
            onDismissRequest = { if (!busy) pending = null },
            title = { Text("Pair with this server?") },
            text = {
                Column(verticalArrangement = Arrangement.spacedBy(8.dp)) {
                    Text(link.host, fontWeight = FontWeight.Bold)
                    Text("Only continue if this is your own machine. The code works once.")
                    Text(
                        if (link.pins.isNotEmpty() && link.host.endsWith(".ts.net")) "Certificate pinned to Let's Encrypt roots."
                        else "No certificate pins: the normal Android trust store is used.",
                        style = MaterialTheme.typography.bodySmall,
                    )
                }
            },
            confirmButton = {
                Button(enabled = !busy, onClick = {
                    busy = true
                    scope.launch {
                        try {
                            val device = client.pair(link)
                            pending = null
                            onPaired(device)
                        } catch (e: Exception) {
                            pending = null
                            error = pairingError(e)
                        } finally {
                            busy = false
                        }
                    }
                }) { Text("Pair") }
            },
            dismissButton = { TextButton(enabled = !busy, onClick = { pending = null }) { Text("Cancel") } },
        )
    }
}

/**
 * "This device": the phones paired with the server, this one marked, and a button that removes
 * this phone (the server forgets its token; the caller then signs out locally via [onRemoved]).
 */
@Composable
fun ThisDeviceScreen(
    baseUrl: String,
    token: String,
    pins: List<String>,
    onRemoved: () -> Unit,
    client: PairingClient = remember { PairingClient() },
) {
    var devices by remember { mutableStateOf<List<DeviceInfo>?>(null) }
    var error by remember { mutableStateOf<String?>(null) }
    var confirm by remember { mutableStateOf<DeviceInfo?>(null) }
    val scope = rememberCoroutineScope()

    LaunchedEffect(baseUrl, token) {
        runCatching { client.devices(baseUrl, token, pins) }
            .onSuccess { devices = it }
            .onFailure { error = pairingError(it) }
    }

    Column(Modifier.fillMaxWidth().padding(16.dp), verticalArrangement = Arrangement.spacedBy(12.dp)) {
        Text("Paired devices", style = MaterialTheme.typography.titleLarge)
        error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
        devices?.forEach { d ->
            Card(Modifier.fillMaxWidth()) {
                Column(Modifier.padding(16.dp), verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Text(d.name + if (d.current) "  (this phone)" else "", fontWeight = FontWeight.Bold)
                    Text("Can: " + d.scopes.joinToString(", ") { scopeLabel(it) })
                    Text("Last seen: " + (d.last_seen_at ?: "never"), style = MaterialTheme.typography.bodySmall)
                    if (d.current) {
                        Button(
                            onClick = { confirm = d },
                            colors = ButtonDefaults.buttonColors(containerColor = MaterialTheme.colorScheme.error),
                        ) { Text("Remove this phone") }
                    }
                }
            }
        }
    }

    confirm?.let { d ->
        AlertDialog(
            onDismissRequest = { confirm = null },
            title = { Text("Remove this phone?") },
            text = { Text("The server stops accepting this phone's key straight away. To use the app again you'll need a new QR code.") },
            confirmButton = {
                Button(onClick = {
                    scope.launch {
                        runCatching { client.revoke(baseUrl, token, d.device_id, pins) }
                            .onSuccess { confirm = null; onRemoved() }
                            .onFailure { confirm = null; error = pairingError(it) }
                    }
                }) { Text("Remove") }
            },
            dismissButton = { TextButton(onClick = { confirm = null }) { Text("Cancel") } },
        )
    }
}

fun scopeLabel(scope: String): String = when (scope) {
    "read" -> "view"
    "control" -> "pause/resume/kill"
    "funding" -> "deposit/withdraw"
    else -> scope
}
