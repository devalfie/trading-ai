package com.devalfie.tradingai

import android.content.Intent
import android.os.Bundle
import android.view.WindowManager
import androidx.activity.compose.setContent
import androidx.activity.enableEdgeToEdge
import androidx.activity.viewModels
import androidx.compose.runtime.getValue
import androidx.fragment.app.FragmentActivity
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import com.devalfie.tradingai.push.Alerts
import com.devalfie.tradingai.security.BiometricGate
import com.devalfie.tradingai.ui.AppViewModel
import com.devalfie.tradingai.ui.TradingApp
import com.devalfie.tradingai.ui.theme.TradingTheme

// FragmentActivity (not plain ComponentActivity) because BiometricPrompt needs it.
class MainActivity : FragmentActivity() {
    private val viewModel: AppViewModel by viewModels()

    // On some phones the PIN fallback opens a separate screen, which stops this activity.
    // Without this flag that would re-lock the app and prompt a second time.
    private var authInProgress = false

    override fun onCreate(savedInstanceState: Bundle?) {
        super.onCreate(savedInstanceState)
        // Blocks screenshots, screen recording and the preview in the recent-apps list.
        window.setFlags(WindowManager.LayoutParams.FLAG_SECURE, WindowManager.LayoutParams.FLAG_SECURE)
        enableEdgeToEdge()
        Alerts.createChannels(this)
        if (savedInstanceState == null) handlePairingIntent(intent)
        setContent {
            val state by viewModel.state.collectAsStateWithLifecycle()
            TradingTheme {
                TradingApp(
                    state = state,
                    viewModel = viewModel,
                    onUnlockRequest = ::unlock,
                    authenticate = ::confirmAction,
                )
            }
        }
    }

    override fun onNewIntent(intent: Intent) {
        super.onNewIntent(intent)
        handlePairingIntent(intent)
    }

    /** Hands a tradingai://pair link to the view model; it is only acted on after unlocking. */
    private fun handlePairingIntent(intent: Intent?) {
        handleAlertIntent(intent)
        val data = intent?.data ?: return
        if (intent.action == Intent.ACTION_VIEW && data.scheme == "tradingai") viewModel.onPairingLink(data.toString())
        intent.data = null // don't re-handle it after a configuration change
    }

    private fun handleAlertIntent(intent: Intent?) {
        if (intent?.getStringExtra(Alerts.EXTRA_OPEN) == Alerts.OPEN_ACTIVITY) {
            viewModel.openTab("Activity")
            intent.removeExtra(Alerts.EXTRA_OPEN)
        }
    }

    override fun onStart() {
        super.onStart()
        if (viewModel.state.value.locked && !authInProgress) unlock()
    }

    override fun onStop() {
        super.onStop()
        if (!isChangingConfigurations && !authInProgress) viewModel.lock()
    }

    /** Biometric (or PIN) check before a sensitive action, without re-locking the app meanwhile. */
    private fun confirmAction(title: String, subtitle: String, onSuccess: () -> Unit, onError: (String) -> Unit) {
        if (!BiometricGate.canAuthenticate(this)) {
            onError("Set up a fingerprint, face unlock or screen lock on this phone first.")
            return
        }
        authInProgress = true
        BiometricGate.prompt(
            this,
            onSuccess = { authInProgress = false; onSuccess() },
            onError = { authInProgress = false; onError(it) },
            title = title,
            subtitle = subtitle,
        )
    }

    private fun unlock() {
        if (!BiometricGate.canAuthenticate(this)) {
            viewModel.onUnlockFailed("Set up a fingerprint, face unlock or screen lock on this phone to use the app.")
            return
        }
        authInProgress = true
        BiometricGate.prompt(
            this,
            onSuccess = { authInProgress = false; viewModel.onUnlocked() },
            onError = { authInProgress = false; viewModel.onUnlockFailed(it) },
        )
    }
}
