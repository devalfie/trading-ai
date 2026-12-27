package com.devalfie.tradingai.ui

import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.PaddingValues
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.NavigationBar
import androidx.compose.material3.NavigationBarItem
import androidx.compose.material3.Scaffold
import androidx.compose.material3.SnackbarHost
import androidx.compose.material3.Surface
import androidx.compose.material3.SnackbarHostState
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.material3.TopAppBar
import androidx.compose.material3.pulltorefresh.PullToRefreshBox
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableIntStateOf
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.LocalUriHandler
import android.Manifest
import android.os.Build
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import com.devalfie.tradingai.explain.WhySheet
import com.devalfie.tradingai.push.Alerts
import androidx.compose.ui.unit.dp
import androidx.compose.ui.window.Dialog
import androidx.compose.ui.window.DialogProperties
import com.devalfie.tradingai.pairing.ThisDeviceScreen
import com.devalfie.tradingai.data.Format
import com.devalfie.tradingai.data.Insights

/** Asks for biometrics (or the phone's PIN) before a sensitive action. */
typealias Authenticate = (title: String, subtitle: String, onSuccess: () -> Unit, onError: (String) -> Unit) -> Unit

/** Five tabs share one line, so their names stop growing before they break mid-word. */
@Composable
private fun TabLabel(text: String) {
    val density = LocalDensity.current
    val size = with(density) { (12.dp * minOf(fontScale, 1.1f)).toSp() }
    Text(text, fontSize = size, maxLines = 1, softWrap = false)
}

private enum class Tab(val label: String) { Overview("Overview"), Positions("Positions"), History("History"), Activity("Activity"), Money("Money") }

@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun DashboardScreen(state: UiState, viewModel: AppViewModel, authenticate: Authenticate) {
    var tab by rememberSaveable { mutableIntStateOf(0) }
    var showDaily by rememberSaveable { mutableStateOf(false) }
    var dialog by remember { mutableStateOf<String?>(null) } // "pause" | "kill" | "settings"
    val snackbar = remember { SnackbarHostState() }
    val uriHandler = LocalUriHandler.current
    val context = LocalContext.current
    val notificationPermission = rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()) { granted ->
        if (granted) viewModel.setAlerts(true) else viewModel.setAlerts(false)
    }

    LaunchedEffect(state.notice) {
        state.notice?.let {
            snackbar.showSnackbar(it)
            viewModel.clearNotice()
        }
    }

    // Money is always there: even with nothing set up on the server it says where money moves.
    val tabs = Tab.entries
    val current = tabs.getOrElse(tab) { Tab.Overview }

    LaunchedEffect(state.requestedTab, tabs) {
        val wanted = tabs.indexOfFirst { it.name == state.requestedTab }
        if (wanted >= 0) {
            tab = wanted
            viewModel.tabOpened()
        }
    }

    Scaffold(
        topBar = {
            TopAppBar(
                title = { Text(if (state.demo) "Trading AI · demo data" else "Trading AI") },
                actions = { TextButton(onClick = { dialog = "settings" }) { Text("Settings") } },
            )
        },
        bottomBar = {
            NavigationBar {
                tabs.forEachIndexed { i, t ->
                    NavigationBarItem(selected = current == t, onClick = { tab = i }, icon = {}, label = { TabLabel(t.label) })
                }
            }
        },
        snackbarHost = { SnackbarHost(snackbar) },
    ) { padding ->
        PullToRefreshBox(
            isRefreshing = state.loading,
            onRefresh = viewModel::refresh,
            modifier = Modifier.fillMaxSize().padding(padding),
        ) {
            val snapshot = state.snapshot
            val list = rememberLazyListState()
            // A keyed list holds its place when a card is added above what is on screen, so
            // a new warning would arrive out of sight. Go to the top to show it.
            LaunchedEffect(state.error) {
                if (state.error != null) list.scrollToItem(0)
            }
            LazyColumn(
                Modifier.fillMaxSize(),
                state = list,
                contentPadding = PaddingValues(16.dp),
                verticalArrangement = Arrangement.spacedBy(12.dp),
            ) {
                snapshot?.accounts?.takeIf { com.devalfie.tradingai.accounts.AccountRules.showSwitcher(it) }?.let { accounts ->
                    item(key = "accounts") {
                        com.devalfie.tradingai.accounts.AccountSwitcher(accounts, state.book, viewModel::selectBook)
                    }
                }
                state.error?.let { err ->
                    item(key = "error") {
                        SectionCard(container = MaterialTheme.colorScheme.errorContainer) {
                            Text(err, color = MaterialTheme.colorScheme.onErrorContainer)
                            if (snapshot?.fetchedAt != null) {
                                Text(
                                    "The figures below are from ${Format.timestamp(snapshot.fetchedAt)}.",
                                    color = MaterialTheme.colorScheme.onErrorContainer,
                                )
                            }
                            TextButton(onClick = viewModel::refresh) { Text("Try again") }
                        }
                    }
                }
                Insights.banner(snapshot?.status, snapshot?.risk)?.let { banner ->
                    item(key = "banner") {
                        SectionCard(
                            container = if (banner.critical) MaterialTheme.colorScheme.errorContainer else MaterialTheme.colorScheme.secondaryContainer,
                        ) { Text(banner.text) }
                    }
                }
                state.updateAvailable?.let { version ->
                    item(key = "update") {
                        SectionCard(container = MaterialTheme.colorScheme.secondaryContainer) {
                            Text("Version $version of the app is available.")
                            TextButton(onClick = { viewModel.checkForUpdates() }) { Text("See update") }
                        }
                    }
                }
                snapshot?.warnings?.takeIf { it.isNotEmpty() }?.let { warnings ->
                    item(key = "warnings") {
                        Text(
                            "Some parts didn't load: " + warnings.joinToString("; "),
                            style = MaterialTheme.typography.bodySmall,
                            color = MaterialTheme.colorScheme.onSurfaceVariant,
                        )
                    }
                }
                if (snapshot == null) {
                    if (!state.loading && state.error == null) item { Text("No data yet. Pull down to refresh.") }
                    return@LazyColumn
                }
                when (current) {
                    Tab.Overview -> overviewItems(
                        snapshot, state.equityRange, viewModel::setEquityRange, state.hasControls, state.busyAction,
                        ControlCallbacks(
                            onPause = { dialog = "pause" },
                            onResume = {
                                authenticate("Resume trading", "Confirm it's you to let the engine trade again", viewModel::resume) {}
                            },
                            onKill = { dialog = "kill" },
                            onLimits = viewModel::openLimits,
                            onStrategies = viewModel::openPromotion,
                        ),
                        live = !state.offline && state.error == null,
                    )
                    Tab.Positions -> positionItems(snapshot)
                    Tab.History -> historyItems(snapshot, showDaily, { showDaily = it }, onWhy = { viewModel.openWhy(tradeId = it.tradeId) })
                    Tab.Activity -> activityItems(state.activity, onWhy = { viewModel.openWhy(orderId = it.explanationId) })
                    Tab.Money -> moneyItems(
                        snapshot, state.hasFunding,
                        onDeposit = { viewModel.startTransfer("deposit") },
                        onWithdraw = { viewModel.startTransfer("withdrawal") },
                        onCancel = viewModel::cancelTransfer,
                        onOpenAlpaca = { uriHandler.openUri(ALPACA_URL) },
                    )
                }
                if (state.offline) {
                    item(key = "offline") {
                        Text(
                            "Offline copy. Pull down to refresh.",
                            Modifier.fillMaxWidth(),
                            style = MaterialTheme.typography.bodySmall,
                        )
                    }
                }
            }
        }
    }

    when (dialog) {
        "pause" -> PauseDialog(onConfirm = { dialog = null; viewModel.pause() }, onDismiss = { dialog = null })
        "kill" -> KillDialog(
            onConfirm = { typed ->
                dialog = null
                authenticate("Kill switch", "Confirm it's you to close every position", { viewModel.kill(typed) }) {}
            },
            onDismiss = { dialog = null },
        )
        "settings" -> SettingsDialog(
            demo = state.demo,
            pairedAs = state.pairedAs,
            alertsEnabled = state.alertsEnabled,
            instantOn = viewModel.instantAlertsOn(),
            // Push is keyed by paired device on the server, so only paired phones get the option.
            onInstant = if (state.pairedAs != null) { on ->
                if (!on) {
                    viewModel.disableInstantAlerts()
                } else {
                    val activity = context as? android.app.Activity
                    if (activity != null) {
                        org.unifiedpush.android.connector.UnifiedPush.tryUseCurrentOrDefaultDistributor(activity) { ok ->
                            if (ok) viewModel.enableInstantAlerts() else viewModel.showNotice("Install the ntfy app from F-Droid or Play, then try again.")
                        }
                    }
                }
            } else null,
            onTestPush = viewModel::sendTestPush,
            onAlerts = { on ->
                if (on && Build.VERSION.SDK_INT >= Build.VERSION_CODES.TIRAMISU && !Alerts.permitted(context)) {
                    notificationPermission.launch(Manifest.permission.POST_NOTIFICATIONS)
                } else {
                    viewModel.setAlerts(on)
                }
            },
            onDevices = { dialog = "devices" },
            onRePair = { dialog = null; viewModel.startPairing() },
            hasControls = state.hasControls,
            hasFunding = state.hasFunding,
            onSave = viewModel::updateTokens,
            onSignOut = { dialog = null; viewModel.signOut() },
            onDismiss = { dialog = null },
            appVersion = com.devalfie.tradingai.BuildConfig.VERSION_NAME,
            autoUpdateCheck = state.autoUpdateCheck,
            onAutoUpdateCheck = viewModel::setAutoUpdateCheck,
            onCheckUpdates = { dialog = null; viewModel.checkForUpdates() },
        )
        "devices" -> viewModel.pairedConnection()?.let { (url, token, pins) ->
            Dialog(onDismissRequest = { dialog = null }, properties = DialogProperties(usePlatformDefaultWidth = false)) {
                Surface(Modifier.fillMaxSize()) {
                    Column {
                        TextButton(onClick = { dialog = null }) { Text("Close") }
                        ThisDeviceScreen(url, token, pins, onRemoved = { dialog = null; viewModel.signOut() })
                    }
                }
            }
        } ?: LaunchedEffect(Unit) { dialog = null }
    }

    state.limits?.let { limits ->
        Dialog(onDismissRequest = viewModel::closeLimits, properties = DialogProperties(usePlatformDefaultWidth = false)) {
            Surface(Modifier.fillMaxSize()) {
                Column {
                    TextButton(onClick = viewModel::closeLimits) { Text("Close") }
                    com.devalfie.tradingai.controls.LimitsScreen(
                        ui = limits,
                        canChange = state.hasControls,
                        currency = state.snapshot?.account?.currency ?: "USD",
                        onEdit = viewModel::editLimit,
                        onCancelPending = viewModel::cancelPendingLimit,
                        onRetry = viewModel::refreshLimits,
                    )
                }
            }
        }
        val editing = limits.editing?.let { f -> limits.data?.limits?.firstOrNull { it.field == f } }
        if (editing != null) {
            com.devalfie.tradingai.controls.EditLimitDialog(
                limit = editing,
                delayMinutes = limits.data?.loosenDelayMinutes ?: 60,
                currency = state.snapshot?.account?.currency ?: "USD",
                onSubmit = { value, kind ->
                    if (kind == com.devalfie.tradingai.controls.ChangeKind.Loosen) {
                        authenticate("Raise ${editing.label.lowercase()}", "Confirm it's you to allow more risk", {
                            viewModel.changeLimit(editing.field, value)
                        }) { err -> viewModel.showNotice(err) }
                    } else {
                        viewModel.changeLimit(editing.field, value)
                    }
                },
                onDismiss = { viewModel.editLimit(null) },
            )
        }
    }

    state.promotion?.let { promo ->
        var liveConfirm by remember { mutableStateOf<Pair<com.devalfie.tradingai.promotion.StrategyDto, com.devalfie.tradingai.promotion.PromotionRequestDto>?>(null) }
        val approve = { s: com.devalfie.tradingai.promotion.StrategyDto, r: com.devalfie.tradingai.promotion.PromotionRequestDto ->
            authenticate("Approve step up", "Confirm it's you to move ${s.name} to ${com.devalfie.tradingai.promotion.stageLabel(r.toStage)}", {
                viewModel.approvePromotion(s.id, r)
            }) { err -> viewModel.showNotice(err) }
        }
        Dialog(onDismissRequest = viewModel::closePromotion, properties = DialogProperties(usePlatformDefaultWidth = false)) {
            Surface(Modifier.fillMaxSize()) {
                Column {
                    TextButton(onClick = viewModel::closePromotion) { Text("Close") }
                    com.devalfie.tradingai.promotion.PromotionScreen(
                        ui = promo,
                        canApprove = state.hasControls,
                        onOpen = viewModel::openStrategy,
                        onBack = { viewModel.openStrategy(null) },
                        onRequest = viewModel::requestPromotion,
                        onApprove = { s, r -> if (com.devalfie.tradingai.promotion.isLive(r.toStage)) liveConfirm = s to r else approve(s, r) },
                        onReject = { s, r -> viewModel.rejectPromotion(s.id, r) },
                        onRetry = viewModel::refreshPromotion,
                    )
                }
            }
        }
        liveConfirm?.let { (s, r) ->
            com.devalfie.tradingai.promotion.LiveConfirmDialog(r, s.name, onConfirm = { liveConfirm = null; approve(s, r) }, onDismiss = { liveConfirm = null })
        }
    }

    state.update?.let { update ->
        com.devalfie.tradingai.update.UpdateDialog(
            state = update,
            currentVersion = com.devalfie.tradingai.BuildConfig.VERSION_NAME,
            onInstall = viewModel::installUpdate,
            onOpenPermission = { runCatching { context.startActivity(viewModel.updatePermissionIntent()) } },
            onDismiss = viewModel::closeUpdate,
        )
    }

    state.why?.let { why ->
        WhySheet(why, state.snapshot?.account?.currency ?: "USD", onRetry = viewModel::retryWhy, onDismiss = viewModel::closeWhy)
    }

    state.transfer?.let { flow ->
        TransferDialog(
            flow = flow,
            funding = state.snapshot?.funding,
            onAmount = { viewModel.editTransfer(amount = it) },
            onAccount = { viewModel.editTransfer(accountId = it) },
            onSubmit = viewModel::submitTransferRequest,
            onAuthenticate = { ok, err ->
                val verb = if (flow.direction == "deposit") "deposit" else "withdrawal"
                authenticate("Approve $verb", "Confirm it's you to move money", ok, err)
            },
            onBiometricPassed = viewModel::onTransferBiometricPassed,
            onBiometricFailed = viewModel::onTransferBiometricFailed,
            onConfirmTyped = viewModel::editConfirmation,
            onConfirm = viewModel::confirmTransfer,
            onOpenManual = { url -> runCatching { uriHandler.openUri(url) } },
            onDismiss = viewModel::dismissTransfer,
        )
    }
}
