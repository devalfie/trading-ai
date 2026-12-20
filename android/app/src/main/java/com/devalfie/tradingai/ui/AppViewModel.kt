package com.devalfie.tradingai.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.data.DemoRepository
import com.devalfie.tradingai.data.Snapshot
import com.devalfie.tradingai.data.TradingRepository
import com.devalfie.tradingai.security.ServerSettings
import com.devalfie.tradingai.security.SettingsStore
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

data class UiState(
    val locked: Boolean = true,
    val configured: Boolean = false,
    val demo: Boolean = false,
    val loading: Boolean = false,
    val snapshot: Snapshot? = null,
    val error: String? = null,
    val lockMessage: String? = null,
)

class AppViewModel(app: Application) : AndroidViewModel(app) {
    private val store = SettingsStore(app)
    private val _state = MutableStateFlow(UiState(configured = store.isConfigured(), demo = store.isDemo()))
    val state: StateFlow<UiState> = _state

    private var repository: TradingRepository? = null

    fun onUnlocked() {
        _state.update { it.copy(locked = false, lockMessage = null) }
        if (_state.value.configured) refresh()
    }

    fun onUnlockFailed(message: String) = _state.update { it.copy(lockMessage = message) }

    /** Called when the app leaves the screen: hide data and require unlocking again. */
    fun lock() = _state.update { it.copy(locked = true, snapshot = null) }

    fun saveServer(url: String, token: String) {
        try {
            ApiClient(url, token) // validates the address before saving
        } catch (e: IllegalArgumentException) {
            _state.update { it.copy(error = e.message ?: "Invalid server address") }
            return
        }
        store.save(ServerSettings(url, token))
        repository = null
        _state.update { it.copy(configured = true, demo = false, error = null) }
        refresh()
    }

    fun useDemo() {
        store.useDemo()
        repository = null
        _state.update { it.copy(configured = true, demo = true, error = null) }
        refresh()
    }

    fun signOut() {
        store.clear()
        repository = null
        _state.update { UiState(locked = false) }
    }

    fun refresh() {
        val repo = repository() ?: return
        _state.update { it.copy(loading = true, error = null) }
        viewModelScope.launch {
            val result = runCatching { repo.snapshot() }
            _state.update {
                it.copy(
                    loading = false,
                    snapshot = result.getOrNull() ?: it.snapshot,
                    error = result.exceptionOrNull()?.let { e -> e.message ?: "Couldn't reach the server" },
                )
            }
        }
    }

    private fun repository(): TradingRepository? {
        repository?.let { return it }
        val repo = when {
            store.isDemo() -> DemoRepository()
            else -> store.load()?.let { ApiClient(it.baseUrl, it.token) }
        }
        repository = repo
        return repo
    }
}
