package com.devalfie.tradingai.ui

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.viewModelScope
import com.devalfie.tradingai.data.ActivityEntry
import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.data.ApiException
import com.devalfie.tradingai.data.DemoRepository
import com.devalfie.tradingai.data.Insights
import com.devalfie.tradingai.data.Money
import com.devalfie.tradingai.data.Snapshot
import com.devalfie.tradingai.data.StatusDto
import com.devalfie.tradingai.data.TradingRepository
import com.devalfie.tradingai.data.Transfer
import com.devalfie.tradingai.data.TransferCreated
import com.devalfie.tradingai.pairing.PairedDevice
import com.devalfie.tradingai.pairing.PairingStore
import com.devalfie.tradingai.pairing.pinnedClient
import com.devalfie.tradingai.push.AlertPrefs
import com.devalfie.tradingai.push.AlertRules
import com.devalfie.tradingai.push.BackgroundSync
import com.devalfie.tradingai.widget.WidgetPrefs
import com.devalfie.tradingai.widget.WidgetUpdater
import com.devalfie.tradingai.security.OfflineCache
import com.devalfie.tradingai.security.ServerSettings
import com.devalfie.tradingai.security.SettingsStore
import kotlinx.coroutines.Job
import kotlinx.coroutines.delay
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.isActive
import kotlinx.coroutines.launch
import com.devalfie.tradingai.update.UpdateCheck
import com.devalfie.tradingai.update.UpdatePrefs
import com.devalfie.tradingai.update.UpdateUi
import com.devalfie.tradingai.update.Updater
import java.util.UUID

/** The deposit/withdraw flow: amount → request → biometric → type amount again → confirm. */
sealed interface TransferFlow {
    val direction: String

    data class Entering(
        override val direction: String,
        val accountId: String? = null,
        val amount: String = "",
        val error: String? = null,
        val busy: Boolean = false,
        // One key per user action; reused if the same request is retried after a network error.
        val pendingKey: PendingKey? = null,
    ) : TransferFlow

    data class PendingKey(val key: String, val amountWire: String, val accountId: String)

    /** Request accepted by the server; the UI now asks for biometrics. */
    data class AwaitingBiometric(override val direction: String, val created: TransferCreated, val amountWire: String) : TransferFlow

    data class ConfirmAmount(
        override val direction: String,
        val created: TransferCreated,
        val amountWire: String,
        val typed: String = "",
        val error: String? = null,
        val busy: Boolean = false,
    ) : TransferFlow

    data class Done(override val direction: String, val transfer: Transfer, val manualUrl: String?) : TransferFlow
}

data class UiState(
    val locked: Boolean = true,
    val configured: Boolean = false,
    val demo: Boolean = false,
    val loading: Boolean = false,
    val snapshot: Snapshot? = null,
    /** True while [snapshot] comes from the offline cache rather than the server. */
    val offline: Boolean = false,
    val activity: List<ActivityEntry> = emptyList(),
    val equityRange: String = "1m",
    val hasControls: Boolean = false,
    val hasFunding: Boolean = false,
    val error: String? = null,
    val lockMessage: String? = null,
    /** A short message about the last action (shown in a snackbar), then cleared. */
    val notice: String? = null,
    /** Name of a control action in flight ("Pausing…"), to disable buttons. */
    val busyAction: String? = null,
    val transfer: TransferFlow? = null,
    /** Showing the pairing screen; [pairingLink] is a scanned tradingai://pair link, if any. */
    val pairing: Boolean = false,
    val pairingLink: String? = null,
    /** Set when this phone was paired by QR code (one device token instead of shared tokens). */
    val pairedAs: String? = null,
    /** Phone alerts from the background check (every 15 minutes). */
    val alertsEnabled: Boolean = false,
    /** A tab to switch to (from a notification), consumed by the dashboard. */
    val requestedTab: String? = null,
    /** The "Why?" sheet, when open. */
    val why: com.devalfie.tradingai.explain.WhyState? = null,
    /** The app-update dialog, when open. */
    val update: UpdateUi? = null,
    /** A newer signed release was found by the daily check (shown as a small banner). */
    val updateAvailable: String? = null,
    val autoUpdateCheck: Boolean = true,
    /** The trading-limits screen, when open. */
    val limits: com.devalfie.tradingai.controls.LimitsUi? = null,
    /** Account (book) being shown; null = the engine's own. */
    val book: String? = null,
    /** The strategy promotion screen, when open. */
    val promotion: com.devalfie.tradingai.promotion.PromotionUi? = null,
)

class AppViewModel(app: Application) : AndroidViewModel(app) {
    private val store = SettingsStore(app)
    private val cache = OfflineCache(app)
    private val pairingStore = PairingStore(app)
    private val alertPrefs = AlertPrefs(app)
    private val widgetPrefs = WidgetPrefs(app)
    private val updatePrefs = UpdatePrefs(app)
    private val updater by lazy { Updater(app) }
    private val _state = MutableStateFlow(
        UiState(
            configured = store.isConfigured(), demo = store.isDemo(), pairedAs = pairingStore.deviceName,
            alertsEnabled = alertPrefs.enabled, autoUpdateCheck = updatePrefs.autoCheck,
        ),
    )
    val state: StateFlow<UiState> = _state

    internal var repository: TradingRepository? = null   // replaced in tests
    private var pollJob: Job? = null

    // ── lock / setup ────────────────────────────────────────

    // ── pairing ─────────────────────────────────────────────

    /** A tradingai://pair link arrived (camera app, QR). Shown after unlock; nothing is sent yet. */
    fun onPairingLink(link: String) = _state.update { it.copy(pairing = true, pairingLink = link) }

    fun startPairing() = _state.update { it.copy(pairing = true, pairingLink = null) }

    fun cancelPairing() = _state.update { it.copy(pairing = false, pairingLink = null) }

    /** The server accepted the code: keep the device token (Keystore) and the pins, then load data. */
    fun onPaired(device: PairedDevice) {
        store.save(device.toServerSettings())
        pairingStore.save(device)
        cache.clear()
        resetRepository()
        _state.update {
            it.copy(
                pairing = false, pairingLink = null, configured = true, demo = false, error = null,
                snapshot = null, book = null, activity = emptyList(), pairedAs = device.name,
                notice = "Paired as ${device.name}",
            )
        }
        refresh()
        startPolling()
    }

    /** For "Paired devices" in Settings. Null when this phone uses shared tokens or demo data. */
    fun pairedConnection(): Triple<String, String, List<String>>? {
        if (pairingStore.deviceId == null) return null
        val settings = store.load() ?: return null
        return Triple(settings.baseUrl, settings.token, pairingStore.pins)
    }

    fun onUnlocked() {
        _state.update { it.copy(locked = false, lockMessage = null) }
        if (!_state.value.configured) return
        widgetPrefs.markUnlocked() // privacy mode: the widget may show amounts for a while
        BackgroundSync.schedule(getApplication())
        viewModelScope.launch { WidgetUpdater.updateAll(getApplication()) }
        if (_state.value.snapshot == null && !_state.value.demo) {
            cache.load()?.let { cached -> _state.update { it.copy(snapshot = cached, offline = true) } }
        }
        refresh()
        startPolling()
        // Daily, quiet check (real servers only, so demo mode never touches the network).
        if (!_state.value.demo && updatePrefs.dueForCheck(System.currentTimeMillis())) checkForUpdates(quiet = true)
    }

    fun onUnlockFailed(message: String) = _state.update { it.copy(lockMessage = message) }

    /** Called when the app leaves the screen: hide data and require unlocking again. */
    fun lock() {
        pollJob?.cancel()
        // A transfer requested but not yet confirmed is cancelled, not left to expire.
        when (val flow = _state.value.transfer) {
            is TransferFlow.AwaitingBiometric -> cancelOnServer(flow.created.transfer.transferId)
            is TransferFlow.ConfirmAmount -> cancelOnServer(flow.created.transfer.transferId)
            else -> Unit
        }
        _state.update {
            it.copy(locked = true, snapshot = null, book = null, activity = emptyList(), transfer = null, notice = null, why = null, limits = null, promotion = null)
        }
    }

    fun saveServer(url: String, token: String, controlToken: String, fundingToken: String) {
        try {
            ApiClient(url, token) // validates the address before saving
        } catch (e: IllegalArgumentException) {
            _state.update { it.copy(error = e.message ?: "Invalid server address") }
            return
        }
        store.save(ServerSettings(url, token, controlToken.ifBlank { null }, fundingToken.ifBlank { null }))
        pairingStore.clear() // shared tokens replace a paired device
        cache.clear()
        resetRepository()
        _state.update {
            it.copy(configured = true, demo = false, error = null, snapshot = null, book = null, activity = emptyList(), pairedAs = null)
        }
        refresh()
        startPolling()
    }

    /** Adds, replaces or (with blank) removes the optional tokens without signing out. */
    fun updateTokens(controlToken: String?, fundingToken: String?) {
        controlToken?.let { store.setControlToken(it) }
        fundingToken?.let { store.setFundingToken(it) }
        resetRepository()
        _state.update { it.copy(notice = "Tokens updated") }
    }

    fun useDemo() {
        store.useDemo()
        pairingStore.clear()
        cache.clear()
        resetRepository()
        _state.update {
            it.copy(configured = true, demo = true, error = null, snapshot = null, book = null, activity = emptyList(), pairedAs = null)
        }
        refresh()
        startPolling()
    }

    /** Turn phone alerts on or off. The caller has already asked for notification permission. */
    fun setAlerts(enabled: Boolean) {
        alertPrefs.enabled = enabled
        alertPrefs.outage = AlertRules.Outage() // start counting afresh
        if (enabled) alertPrefs.lastSeenId = Insights.newestActivityId(_state.value.activity) // only news from now on
        BackgroundSync.schedule(getApplication())
        _state.update { it.copy(alertsEnabled = enabled, notice = if (enabled) "Alerts on: checked every 15 minutes" else "Alerts off") }
    }

    /** Instant alerts: the UI has picked a UnifiedPush distributor; register with it. */
    fun enableInstantAlerts() {
        org.unifiedpush.android.connector.UnifiedPush.register(getApplication())
        if (!alertPrefs.enabled) setAlerts(true)
        _state.update { it.copy(notice = "Instant alerts: waiting for the ntfy app to connect…") }
    }

    fun disableInstantAlerts() {
        org.unifiedpush.android.connector.UnifiedPush.unregister(getApplication())
        alertPrefs.pushEndpoint = null
        _state.update { it.copy(notice = "Instant alerts off; the 15-minute check continues") }
    }

    fun instantAlertsOn(): Boolean = alertPrefs.pushEndpoint != null

    fun sendTestPush() {
        val api = com.devalfie.tradingai.push.PushApi.client(getApplication()) ?: return
        viewModelScope.launch {
            val msg = runCatching { api.testPush() }.fold(
                { if (it.delivered) "Test alert sent" else "The push server didn't accept it" },
                { it.message ?: "Couldn't send a test alert" },
            )
            _state.update { it.copy(notice = msg) }
        }
    }

    private var whyRequest: Pair<String?, String?>? = null

    /** Opens the "Why?" sheet for a closed trade ([tradeId]) or an order ([orderId]). */
    fun openWhy(tradeId: String? = null, orderId: String? = null) {
        val repo = repository() ?: return
        whyRequest = tradeId to orderId
        _state.update { it.copy(why = com.devalfie.tradingai.explain.WhyState.Loading) }
        viewModelScope.launch {
            val result = runCatching { repo.explanation(tradeId, orderId) }
            if (whyRequest != (tradeId to orderId)) return@launch // closed or replaced meanwhile
            _state.update {
                it.copy(
                    why = result.fold(
                        onSuccess = { e ->
                            if (e == null) com.devalfie.tradingai.explain.WhyState.NotSaved else com.devalfie.tradingai.explain.WhyState.Loaded(e)
                        },
                        onFailure = { e -> com.devalfie.tradingai.explain.WhyState.Failed(e.message ?: "Couldn't load the explanation") },
                    ),
                )
            }
        }
    }

    fun retryWhy() = whyRequest?.let { (t, o) -> openWhy(t, o) }

    fun closeWhy() {
        whyRequest = null
        _state.update { it.copy(why = null) }
    }

    // ── trading limits (bounded controls) ───────────────────

    fun openLimits() {
        _state.update { it.copy(limits = com.devalfie.tradingai.controls.LimitsUi()) }
        refreshLimits()
    }

    fun closeLimits() = _state.update { it.copy(limits = null) }

    fun refreshLimits() {
        val repo = repository() ?: return
        _state.update { s -> s.limits?.let { s.copy(limits = it.copy(loading = true, error = null)) } ?: s }
        viewModelScope.launch {
            val result = runCatching { repo.limits() }
            _state.update { s ->
                val ui = s.limits ?: return@update s
                s.copy(
                    limits = ui.copy(
                        loading = false,
                        data = result.getOrNull() ?: ui.data,
                        error = result.exceptionOrNull()?.let { e -> e.message ?: "Couldn't load the limits" },
                    ),
                )
            }
        }
    }

    fun editLimit(field: String?) = _state.update { s -> s.limits?.let { s.copy(limits = it.copy(editing = field)) } ?: s }

    /** Call for a loosening only after biometric confirmation; tightening needs none. */
    fun changeLimit(field: String, value: Double) {
        val controls = repository()?.controls ?: return
        val ui = _state.value.limits ?: return
        if (ui.busy) return
        _state.update { it.copy(limits = ui.copy(busy = true, editing = null, error = null)) }
        viewModelScope.launch {
            val result = runCatching { controls.changeLimits(mapOf(field to value)) }
            _state.update { s ->
                val cur = s.limits ?: return@update s
                val res = result.getOrNull()
                val change = res?.changes?.firstOrNull()
                s.copy(
                    limits = cur.copy(
                        busy = false,
                        data = res?.let { r -> cur.data?.copy(limits = r.limits) ?: com.devalfie.tradingai.controls.LimitsDto(r.limits) } ?: cur.data,
                        error = result.exceptionOrNull()?.let { e -> e.message ?: "The server didn't accept the change" },
                    ),
                    notice = when (change?.state) {
                        "applied" -> "Limit lowered. It applies to the next order."
                        "pending" -> "Increase requested. It takes effect ${com.devalfie.tradingai.controls.LimitRules.pendingLabel(change.effectiveAt)}."
                        "unchanged" -> "No change"
                        else -> s.notice
                    },
                )
            }
        }
    }

    fun cancelPendingLimit(field: String) {
        val controls = repository()?.controls ?: return
        viewModelScope.launch {
            val result = runCatching { controls.cancelPendingLimit(field) }
            _state.update { it.copy(notice = if (result.isSuccess) "Increase cancelled" else result.exceptionOrNull()?.message) }
            refreshLimits()
        }
    }

    // ── strategy promotion (stream G) ───────────────────────

    private fun updatePromotion(f: (com.devalfie.tradingai.promotion.PromotionUi) -> com.devalfie.tradingai.promotion.PromotionUi) =
        _state.update { s -> s.promotion?.let { s.copy(promotion = f(it)) } ?: s }

    fun openPromotion() {
        _state.update { it.copy(promotion = com.devalfie.tradingai.promotion.PromotionUi()) }
        refreshPromotion()
    }

    fun closePromotion() = _state.update { it.copy(promotion = null) }

    fun refreshPromotion() {
        val api = repository()?.promotion ?: return updatePromotion { it.copy(loading = false, unavailable = true) }
        updatePromotion { it.copy(loading = true, error = null) }
        viewModelScope.launch {
            val result = runCatching { api.strategies() }
            updatePromotion {
                it.copy(
                    loading = false,
                    strategies = result.getOrNull() ?: it.strategies,
                    unavailable = result.isSuccess && result.getOrNull() == null,
                    error = result.exceptionOrNull()?.let { e -> e.message ?: "Couldn't load the strategies" },
                )
            }
        }
    }

    fun openStrategy(id: String?) {
        if (id == null) return updatePromotion { it.copy(detail = null) }
        val api = repository()?.promotion ?: return
        viewModelScope.launch {
            val result = runCatching { api.gates(id) }
            updatePromotion { it.copy(detail = result.getOrNull(), error = result.exceptionOrNull()?.message) }
        }
    }

    private fun promotionAction(strategyId: String, done: String, action: suspend (com.devalfie.tradingai.promotion.PromotionApi) -> Unit) {
        val api = repository()?.promotion ?: return
        if (_state.value.promotion?.busy == true) return
        updatePromotion { it.copy(busy = true, error = null) }
        viewModelScope.launch {
            val result = runCatching { action(api) }
            val list = runCatching { api.strategies() }.getOrNull()
            val gates = runCatching { api.gates(strategyId) }.getOrNull()
            updatePromotion {
                it.copy(
                    busy = false, strategies = list ?: it.strategies, detail = gates ?: it.detail,
                    error = result.exceptionOrNull()?.let { e -> e.message ?: "The server didn't accept that" },
                )
            }
            if (result.isSuccess) _state.update { it.copy(notice = done) }
        }
    }

    fun requestPromotion(strategyId: String) =
        promotionAction(strategyId, "Step-up requested. Approve it to take effect.") { it.requestPromotion(strategyId) }

    /** Call only after biometrics (and, for live stages, the typed LIVE confirmation). */
    fun approvePromotion(strategyId: String, request: com.devalfie.tradingai.promotion.PromotionRequestDto) =
        promotionAction(strategyId, "Approved: now at ${com.devalfie.tradingai.promotion.stageLabel(request.toStage)}") {
            it.approve(strategyId, request)
        }

    fun rejectPromotion(strategyId: String, request: com.devalfie.tradingai.promotion.PromotionRequestDto) =
        promotionAction(strategyId, "Step-up rejected") { it.reject(strategyId, request, "rejected from phone") }

    // ── app updates ─────────────────────────────────────────

    /** Look for a newer signed release. [quiet] = the daily check: only a banner, no dialog. */
    fun checkForUpdates(quiet: Boolean = false) {
        if (!quiet) _state.update { it.copy(update = UpdateUi.Checking) }
        viewModelScope.launch {
            val result = runCatching { updater.check() }
            updatePrefs.lastCheckMillis = System.currentTimeMillis()
            val found = result.getOrNull()
            if (found is UpdateCheck.Available) _state.update { it.copy(updateAvailable = found.manifest.versionName) }
            if (quiet) return@launch
            _state.update {
                it.copy(
                    update = when (found) {
                        is UpdateCheck.Available -> UpdateUi.Available(found.manifest)
                        is UpdateCheck.Blocked -> UpdateUi.Blocked(found.reason)
                        UpdateCheck.UpToDate -> UpdateUi.UpToDate
                        null -> UpdateUi.Failed(result.exceptionOrNull()?.message ?: "Couldn't check for updates")
                    },
                )
            }
        }
    }

    /** Download, verify and hand the release to Android's installer. */
    fun installUpdate() {
        val manifest = when (val u = _state.value.update) {
            is UpdateUi.Available -> u.manifest
            is UpdateUi.NeedsPermission -> u.manifest
            else -> return
        }
        if (!updater.canInstall()) {
            _state.update { it.copy(update = UpdateUi.NeedsPermission(manifest)) }
            return
        }
        _state.update { it.copy(update = UpdateUi.Downloading(manifest, 0f)) }
        viewModelScope.launch {
            val result = runCatching {
                val file = updater.download(manifest) { p ->
                    _state.update { s -> if (s.update is UpdateUi.Downloading) s.copy(update = UpdateUi.Downloading(manifest, p)) else s }
                }
                updater.install(file)
            }
            _state.update {
                it.copy(update = result.fold({ UpdateUi.Installing }, { e -> UpdateUi.Failed(e.message ?: "The update failed") }))
            }
        }
    }

    fun updatePermissionIntent() = updater.installPermissionIntent()

    fun closeUpdate() = _state.update { it.copy(update = null) }

    fun setAutoUpdateCheck(on: Boolean) {
        updatePrefs.autoCheck = on
        _state.update { it.copy(autoUpdateCheck = on) }
    }

    fun openTab(tab: String) = _state.update { it.copy(requestedTab = tab) }

    fun tabOpened() = _state.update { it.copy(requestedTab = null) }

    fun signOut() {
        runCatching { org.unifiedpush.android.connector.UnifiedPush.unregister(getApplication()) }
        pollJob?.cancel()
        BackgroundSync.cancel(getApplication())
        alertPrefs.clear()
        widgetPrefs.clear()
        store.clear()
        pairingStore.clear()
        cache.clear()
        repository = null
        _state.update { UiState(locked = false) }
        viewModelScope.launch { WidgetUpdater.updateAll(getApplication()) }
    }

    fun showNotice(text: String) = _state.update { it.copy(notice = text) }

    fun clearNotice() = _state.update { it.copy(notice = null) }

    // ── data ────────────────────────────────────────────────

    /** A network failure in words a person can act on; the server's own answers are kept. */
    private fun unreachable(e: Throwable): String = when {
        e is java.io.IOException && e !is ApiException ->
            "Can't reach your trading computer. Check that it is on and awake, and that Tailscale is " +
                "connected on both devices."
        else -> e.message ?: "Couldn't reach the server"
    }

    fun refresh() {
        val repo = repository() ?: return
        _state.update { it.copy(loading = true, error = null) }
        viewModelScope.launch {
            val book = _state.value.book
            val result = runCatching { repo.snapshot(_state.value.equityRange, book) }
            val feed = runCatching { repo.activity(null, 100) }.getOrNull()
            // The offline cache and widget always describe the engine's own account.
            result.getOrNull()?.let { if (!_state.value.demo && book == null) cache.save(it) }
            // Polling must know, or it never clears this warning when the computer is back.
            if (result.exceptionOrNull()?.let(::isGone) == true) lostContact = true
            _state.update {
                it.copy(
                    loading = false,
                    snapshot = result.getOrNull() ?: it.snapshot,
                    offline = if (result.isSuccess) false else it.offline,
                    activity = feed?.let { f -> Insights.mergeActivity(it.activity, f) } ?: it.activity,
                    error = result.exceptionOrNull()?.let { e -> unreachable(e) },
                )
            }
        }
    }

    /** Switch the dashboard to another account (book); null = the engine's own. */
    fun selectBook(book: String?) {
        val target = book?.takeUnless { b -> _state.value.snapshot?.accounts?.books?.any { it.book == b && it.isDefault } == true }
        if (target == _state.value.book) return
        _state.update { it.copy(book = target, snapshot = it.snapshot?.copy(positions = emptyList(), trades = emptyList())) }
        refresh()
    }

    fun setEquityRange(range: String) {
        if (range == _state.value.equityRange) return
        _state.update { it.copy(equityRange = range) }
        val repo = repository() ?: return
        viewModelScope.launch {
            runCatching { repo.equity(range, _state.value.book) }.onSuccess { curve ->
                _state.update { s -> s.copy(snapshot = s.snapshot?.copy(equity = curve)) }
            }.onFailure { e -> _state.update { it.copy(notice = e.message ?: "Couldn't load the chart") } }
        }
    }

    private var lostContact = false

    /** Polls the activity feed (only new entries, via after_id) and the engine status while unlocked. */
    private fun startPolling() {
        pollJob?.cancel()
        pollJob = viewModelScope.launch {
            var wait = POLL_MS
            while (isActive) {
                delay(wait)
                wait = POLL_MS
                val repo = repository() ?: continue
                if (_state.value.locked) continue
                val after = Insights.newestActivityId(_state.value.activity)
                val result = runCatching {
                    val new = repo.activity(after, 50)
                    if (new.isNotEmpty()) _state.update { it.copy(activity = Insights.mergeActivity(it.activity, new)) }
                    applyStatus(repo.status())
                }
                // Rate limited: wait as long as the server asks (at least the normal interval).
                (result.exceptionOrNull() as? ApiException)?.takeIf { it.status == 429 }?.let { e ->
                    wait = maxOf(POLL_MS, (e.retryAfterSeconds ?: 60) * 1000)
                }
                noteContact(result.exceptionOrNull())
            }
        }
    }

    /**
     * Says so when the computer stops answering while the app is open: old figures and
     * "nothing needs you" must not stay up as if they were current. Reloads once it answers again.
     */
    private fun noteContact(failure: Throwable?) {
        if (failure != null && isGone(failure)) {
            lostContact = true
            _state.update { it.copy(error = unreachable(failure)) }
        } else if (failure == null && lostContact) {
            lostContact = false
            refresh()
        }
    }

    private fun isGone(failure: Throwable) =
        if (failure is ApiException) failure.status >= 500 else failure is java.io.IOException

    private fun applyStatus(status: StatusDto) =
        _state.update { s -> s.copy(snapshot = s.snapshot?.copy(status = status)) }

    // ── engine controls (control token) ─────────────────────

    fun pause() = control("Pausing…", "Paused. No new orders will be placed.") { it.pause("paused from phone") }

    /** Call only after biometric confirmation. */
    fun resume() = control("Resuming…", "Resumed. Trading continues.") { it.resume() }

    /** Call only after the user typed KILL and passed biometric confirmation. */
    fun kill(typed: String) {
        if (typed.trim() != "KILL") {
            _state.update { it.copy(notice = "Type KILL in capitals to confirm.") }
            return
        }
        control("Stopping everything…", "Kill switch fired: paused and closing all positions.") {
            it.kill("KILL", "kill switch from phone")
        }
    }

    private fun control(busy: String, done: String, action: suspend (com.devalfie.tradingai.data.EngineControls) -> StatusDto) {
        val controls = repository()?.controls ?: return
        if (_state.value.busyAction != null) return
        _state.update { it.copy(busyAction = busy) }
        viewModelScope.launch {
            runCatching { action(controls) }
                .onSuccess { status ->
                    applyStatus(status)
                    _state.update { it.copy(busyAction = null, notice = done) }
                    refresh()
                }
                .onFailure { e -> _state.update { it.copy(busyAction = null, notice = controlFailure(e)) } }
        }
    }

    private fun controlFailure(e: Throwable): String = when {
        e is ApiException && e.status == 403 ->
            "Nothing changed: this phone isn't allowed to control the engine. Pair it again with control rights " +
                "(trading-ai pair --scopes read,control)."
        else -> e.message ?: "The server didn't respond"
    }

    // ── funding (funding token) ─────────────────────────────

    fun startTransfer(direction: String) {
        val accounts = _state.value.snapshot?.funding?.accounts.orEmpty()
        val first = accounts.firstOrNull { direction == "deposit" || Insights.withdrawalsAllowed(it) }
        _state.update { it.copy(transfer = TransferFlow.Entering(direction, accountId = first?.accountId)) }
    }

    fun editTransfer(amount: String? = null, accountId: String? = null) = _state.update { s ->
        val flow = s.transfer as? TransferFlow.Entering ?: return@update s
        s.copy(transfer = flow.copy(amount = amount ?: flow.amount, accountId = accountId ?: flow.accountId, error = null))
    }

    fun editConfirmation(typed: String) = _state.update { s ->
        val flow = s.transfer as? TransferFlow.ConfirmAmount ?: return@update s
        s.copy(transfer = flow.copy(typed = typed, error = null))
    }

    /** Step 1: validate and POST the request (with a fresh idempotency key). */
    fun submitTransferRequest() {
        val flow = _state.value.transfer as? TransferFlow.Entering ?: return
        if (flow.busy) return
        val funding = repository()?.funding ?: return
        val accountId = flow.accountId ?: return setEnteringError("Choose a bank account.")
        val max = _state.value.snapshot?.funding?.availableToWithdraw
            ?.takeIf { flow.direction == "withdrawal" }?.let(Money::fromServer)
        val parsed = when (val p = Money.parse(flow.amount, max)) {
            is Money.Parsed.Invalid -> return setEnteringError(p.reason)
            is Money.Parsed.Ok -> p
        }
        val key = flow.pendingKey?.takeIf { it.amountWire == parsed.wire && it.accountId == accountId }
            ?: TransferFlow.PendingKey(UUID.randomUUID().toString(), parsed.wire, accountId)
        _state.update { it.copy(transfer = flow.copy(busy = true, error = null, pendingKey = key)) }
        viewModelScope.launch {
            runCatching { funding.requestTransfer(flow.direction, parsed.wire, accountId, key.key) }
                .onSuccess { created ->
                    _state.update { it.copy(transfer = TransferFlow.AwaitingBiometric(flow.direction, created, parsed.wire)) }
                }
                .onFailure { e ->
                    _state.update { s ->
                        val current = s.transfer as? TransferFlow.Entering ?: return@update s
                        s.copy(transfer = current.copy(busy = false, error = e.message ?: "The server didn't respond"))
                    }
                }
        }
    }

    private fun setEnteringError(message: String) = _state.update { s ->
        val flow = s.transfer as? TransferFlow.Entering ?: return@update s
        s.copy(transfer = flow.copy(error = message))
    }

    /** Step 2: biometric passed → ask the user to type the amount again. */
    fun onTransferBiometricPassed() = _state.update { s ->
        val flow = s.transfer as? TransferFlow.AwaitingBiometric ?: return@update s
        s.copy(transfer = TransferFlow.ConfirmAmount(flow.direction, flow.created, flow.amountWire))
    }

    /** Biometric refused or cancelled: cancel the request on the server so it can't be confirmed later. */
    fun onTransferBiometricFailed(message: String) {
        val flow = _state.value.transfer as? TransferFlow.AwaitingBiometric ?: return
        cancelOnServer(flow.created.transfer.transferId)
        _state.update { it.copy(transfer = null, notice = "Transfer cancelled: $message") }
    }

    /** Step 3: POST confirm with the challenge and the re-typed amount. */
    fun confirmTransfer() {
        val flow = _state.value.transfer as? TransferFlow.ConfirmAmount ?: return
        if (flow.busy) return
        val funding = repository()?.funding ?: return
        if (!Money.sameAmount(flow.amountWire, flow.typed)) {
            _state.update { it.copy(transfer = flow.copy(error = "That isn't the amount you entered. Type it again exactly.")) }
            return
        }
        val typed = (Money.parse(flow.typed) as Money.Parsed.Ok).wire
        _state.update { it.copy(transfer = flow.copy(busy = true, error = null)) }
        viewModelScope.launch {
            runCatching { funding.confirmTransfer(flow.created.transfer.transferId, flow.created.challenge, typed) }
                .onSuccess { transfer ->
                    val funding = _state.value.snapshot?.funding
                    val manual = if (transfer.provider == "manual" || funding?.provider == "manual") {
                        Insights.safeManualUrl(funding?.manualUrl)
                    } else {
                        null
                    }
                    _state.update { it.copy(transfer = TransferFlow.Done(flow.direction, transfer, manual)) }
                    refresh()
                }
                .onFailure { e ->
                    val ended = e is ApiException && e.code in setOf("not_awaiting_confirmation", "unknown_transfer")
                    _state.update { s ->
                        if (ended) {
                            s.copy(transfer = null, notice = e.message)
                        } else {
                            val current = s.transfer as? TransferFlow.ConfirmAmount ?: return@update s
                            s.copy(transfer = current.copy(busy = false, typed = "", error = e.message ?: "The server didn't respond"))
                        }
                    }
                    if (ended) refresh()
                }
        }
    }

    /** Closes the flow; a request that was made but not confirmed is cancelled on the server. */
    fun dismissTransfer() {
        when (val flow = _state.value.transfer) {
            is TransferFlow.AwaitingBiometric -> cancelOnServer(flow.created.transfer.transferId)
            is TransferFlow.ConfirmAmount -> cancelOnServer(flow.created.transfer.transferId)
            else -> Unit
        }
        _state.update { it.copy(transfer = null) }
    }

    fun cancelTransfer(transferId: String) {
        val funding = repository()?.funding ?: return
        viewModelScope.launch {
            runCatching { funding.cancelTransfer(transferId) }
                .onSuccess { _state.update { it.copy(notice = "Transfer cancelled") }; refresh() }
                .onFailure { e -> _state.update { it.copy(notice = e.message ?: "Couldn't cancel") } }
        }
    }

    private fun cancelOnServer(transferId: String) {
        val funding = repository()?.funding ?: return
        viewModelScope.launch { runCatching { funding.cancelTransfer(transferId) }; refresh() }
    }

    // ── plumbing ────────────────────────────────────────────

    private fun resetRepository() {
        repository = null
        repository()
    }

    private fun repository(): TradingRepository? {
        repository?.let { return it }
        val repo = when {
            store.isDemo() -> DemoRepository()
            else -> store.load()?.let {
                // A paired phone pins the server's certificate roots from the QR code (Tailscale hosts).
                val http = if (pairingStore.deviceId != null) pinnedClient(it.baseUrl, pairingStore.pins) else ApiClient.defaultClient()
                ApiClient(it.baseUrl, it.token, it.controlToken, it.fundingToken, http)
            }
        }
        repository = repo
        _state.update { it.copy(hasControls = repo?.controls != null, hasFunding = repo?.funding != null) }
        return repo
    }

    private companion object {
        const val POLL_MS = 15_000L
    }
}
