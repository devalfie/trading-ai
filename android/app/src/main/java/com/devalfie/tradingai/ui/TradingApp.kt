package com.devalfie.tradingai.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.verticalScroll
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Scaffold
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.unit.dp
import com.devalfie.tradingai.pairing.PairingScreen

@Composable
fun TradingApp(state: UiState, viewModel: AppViewModel, onUnlockRequest: () -> Unit, authenticate: Authenticate) {
    when {
        state.locked -> LockScreen(state.lockMessage, onUnlockRequest)
        state.pairing -> Scaffold { padding ->
            Box(Modifier.padding(padding)) {
                // No in-app scanner: the phone's camera app opens tradingai://pair links directly.
                PairingScreen(onPaired = viewModel::onPaired, onCancel = viewModel::cancelPairing, initialLink = state.pairingLink)
            }
        }
        !state.configured -> SetupScreen(state.error, viewModel::saveServer, viewModel::useDemo, viewModel::startPairing)
        else -> DashboardScreen(state, viewModel, authenticate)
    }
}

@Composable
private fun LockScreen(message: String?, onUnlock: () -> Unit) {
    Scaffold { padding ->
        Column(
            Modifier.fillMaxSize().padding(padding).padding(32.dp),
            verticalArrangement = Arrangement.Center,
            horizontalAlignment = Alignment.CenterHorizontally,
        ) {
            Text("Trading AI is locked", style = MaterialTheme.typography.headlineSmall)
            Spacer(Modifier.height(12.dp))
            message?.let {
                Text(it, color = MaterialTheme.colorScheme.error)
                Spacer(Modifier.height(12.dp))
            }
            Button(onClick = onUnlock) { Text("Unlock") }
        }
    }
}

@Composable
private fun SetupScreen(error: String?, onSave: (String, String, String, String) -> Unit, onDemo: () -> Unit, onPair: () -> Unit) {
    var url by rememberSaveable { mutableStateOf("https://") }
    // Not saved across process death on purpose: the token should only live in the encrypted store.
    var token by androidx.compose.runtime.remember { mutableStateOf("") }
    var controlToken by androidx.compose.runtime.remember { mutableStateOf("") }
    var fundingToken by androidx.compose.runtime.remember { mutableStateOf("") }
    var manual by rememberSaveable { mutableStateOf(false) }
    Scaffold { padding ->
        Column(
            Modifier.fillMaxSize().padding(padding).verticalScroll(rememberScrollState()).padding(24.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp),
        ) {
            Text("Connect to your server", style = MaterialTheme.typography.headlineSmall)
            Text(
                "This app shows what your trading computer is doing. On that computer run:",
                style = MaterialTheme.typography.bodyMedium,
            )
            Text(
                "trading-ai pair --name \"My phone\" --scopes read,control",
                style = MaterialTheme.typography.bodyMedium,
                fontFamily = FontFamily.Monospace,
            )
            Text(
                "Then scan the QR code it shows with this phone's camera. \"control\" lets this phone " +
                    "pause trading; leave it off to only look.",
                style = MaterialTheme.typography.bodyMedium,
            )
            Button(onClick = onPair, modifier = Modifier.fillMaxWidth()) { Text("Pair with a code") }
            OutlinedButton(onClick = onDemo, modifier = Modifier.fillMaxWidth()) {
                Text("Try with demo data")
            }
            error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
            if (!manual) {
                TextButton(onClick = { manual = true }) { Text("Type a server address and token instead") }
                return@Column
            }
            Text(
                "Enter the server's HTTPS address and its read token. The other two tokens are optional " +
                    "and can be added later in Settings.",
                style = MaterialTheme.typography.bodyMedium,
            )
            OutlinedTextField(
                value = url, onValueChange = { url = it }, label = { Text("Server address") },
                singleLine = true, modifier = Modifier.fillMaxWidth(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
            )
            OutlinedTextField(
                value = token, onValueChange = { token = it }, label = { Text("Read token") },
                singleLine = true, modifier = Modifier.fillMaxWidth(),
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
            )
            TokenField("Control token (optional)", controlToken) { controlToken = it }
            TokenField("Funding token (optional)", fundingToken) { fundingToken = it }
            OutlinedButton(
                onClick = { onSave(url, token, controlToken, fundingToken) },
                enabled = url.length > "https://".length && token.isNotBlank(),
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Connect") }
        }
    }
}
