package com.devalfie.tradingai.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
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
import androidx.compose.ui.unit.dp

@Composable
fun TradingApp(state: UiState, viewModel: AppViewModel, onUnlockRequest: () -> Unit) {
    when {
        state.locked -> LockScreen(state.lockMessage, onUnlockRequest)
        !state.configured -> SetupScreen(state.error, viewModel::saveServer, viewModel::useDemo)
        else -> DashboardScreen(state, onRefresh = viewModel::refresh, onSignOut = viewModel::signOut)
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
private fun SetupScreen(error: String?, onSave: (String, String) -> Unit, onDemo: () -> Unit) {
    var url by rememberSaveable { mutableStateOf("https://") }
    // Not saved across process death on purpose: the token should only live in the encrypted store.
    var token by androidx.compose.runtime.remember { mutableStateOf("") }
    Scaffold { padding ->
        Column(
            Modifier.fillMaxSize().padding(padding).padding(24.dp),
            verticalArrangement = Arrangement.spacedBy(16.dp),
        ) {
            Text("Connect to your server", style = MaterialTheme.typography.headlineSmall)
            Text(
                "Enter the HTTPS address of your trading-ai server and the read-only API token it gave you. " +
                    "The app can only view your account; it can't trade or move money.",
                style = MaterialTheme.typography.bodyMedium,
            )
            OutlinedTextField(
                value = url, onValueChange = { url = it }, label = { Text("Server address") },
                singleLine = true, modifier = Modifier.fillMaxWidth(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Uri),
            )
            OutlinedTextField(
                value = token, onValueChange = { token = it }, label = { Text("API token") },
                singleLine = true, modifier = Modifier.fillMaxWidth(),
                visualTransformation = PasswordVisualTransformation(),
                keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Password),
            )
            error?.let { Text(it, color = MaterialTheme.colorScheme.error) }
            Button(
                onClick = { onSave(url, token) },
                enabled = url.length > "https://".length && token.isNotBlank(),
                modifier = Modifier.fillMaxWidth(),
            ) { Text("Connect") }
            OutlinedButton(onClick = onDemo, modifier = Modifier.fillMaxWidth()) {
                Text("Try with demo data")
            }
        }
    }
}

@Composable
internal fun SignOutButton(onSignOut: () -> Unit) {
    TextButton(onClick = onSignOut) { Text("Disconnect") }
}
