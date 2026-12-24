package com.devalfie.tradingai.ui

import android.os.Looper
import androidx.compose.ui.test.assertCountEquals
import androidx.compose.ui.test.assertIsDisplayed
import androidx.compose.ui.test.hasAnyAncestor
import androidx.compose.ui.test.hasClickAction
import androidx.compose.ui.test.isDialog
import androidx.compose.ui.test.assertIsEnabled
import androidx.compose.ui.test.assertIsNotEnabled
import androidx.compose.ui.test.hasSetTextAction
import androidx.compose.ui.test.hasText
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.test.onAllNodesWithText
import androidx.compose.ui.test.onFirst
import androidx.compose.ui.test.onNodeWithText
import androidx.compose.ui.test.performClick
import androidx.compose.ui.test.performSemanticsAction
import androidx.compose.ui.semantics.SemanticsActions
import androidx.compose.ui.test.performScrollToNode
import androidx.compose.ui.test.performTextInput
import androidx.compose.ui.test.hasScrollToNodeAction
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.compose.runtime.getValue
import androidx.compose.runtime.setValue
import androidx.test.core.app.ApplicationProvider
import com.devalfie.tradingai.explain.WhyState
import com.devalfie.tradingai.ui.theme.TradingTheme
import com.devalfie.tradingai.update.UpdateDialog
import com.devalfie.tradingai.update.UpdateManifest
import com.devalfie.tradingai.update.UpdateUi
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.time.Duration

/**
 * Every screen, in demo mode, on a JVM (Robolectric): setup, lock, pairing, the five tabs,
 * settings, engine controls, "Why?", the practice transfer and the update dialog.
 * Biometrics are replaced by a fake that records what it was asked and then succeeds.
 */
@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35], qualifiers = "w411dp-h891dp-xxhdpi")
class ScreensTest {
    @get:Rule val rule = createComposeRule()

    private val prompts = mutableListOf<String>()
    private val authenticate: Authenticate = { title, _, ok, _ -> prompts += title; ok() }

    private fun start(unlock: Boolean = true, demo: Boolean = true, render: Boolean = true): AppViewModel {
        // Spinners are infinite animations; with the clock advancing on its own Compose never
        // counts as idle while one shows. Time is moved on by hand in settle() instead.
        rule.mainClock.autoAdvance = false
        val vm = AppViewModel(ApplicationProvider.getApplicationContext())
        if (unlock) vm.onUnlocked()
        if (demo) vm.useDemo()
        if (render) rule.setContent {
            val state by vm.state.collectAsStateWithLifecycle()
            TradingTheme { TradingApp(state, vm, onUnlockRequest = { vm.onUnlocked() }, authenticate = authenticate) }
        }
        settle()
        return vm
    }

    /** Let the demo repository's simulated network delays run, then let Compose catch up. */
    private fun settle(seconds: Long = 2) {
        rule.waitForIdle()
        shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(seconds))
        rule.mainClock.advanceTimeBy(1_000)
        rule.waitForIdle()
    }

    private fun tab(label: String) {
        rule.onAllNodesWithText(label).onFirst().performClick()
        settle()
    }

    private fun scrollTo(text: String) {
        // Scrolling needs frames: with the clock held, performScrollToNode spins for ever
        // once the target is further than one screen down.
        rule.mainClock.autoAdvance = true
        rule.onAllNodes(hasScrollToNodeAction()).onFirst().performScrollToNode(hasText(text, substring = true))
        rule.waitForIdle()
        rule.mainClock.autoAdvance = false
    }

    @Test fun `first run shows setup and enters demo mode`() {
        start(demo = false)
        rule.onNodeWithText("Connect to your server").assertIsDisplayed()
        rule.onNodeWithText("Type a server address and token instead").performClick()
        settle()
        rule.onNodeWithText("Connect").assertIsNotEnabled() // nothing typed yet
        rule.onNodeWithText("Try with demo data").performClick()
        settle()
        rule.onNodeWithText("Trading AI · demo data").assertIsDisplayed()
    }

    @Test fun `locked app shows only the lock screen`() {
        start(unlock = false, demo = false)
        rule.onNodeWithText("Trading AI is locked").assertIsDisplayed()
        rule.onAllNodesWithText("What you have").assertCountEquals(0)
        rule.onNodeWithText("Unlock").performClick()
        settle()
        rule.onNodeWithText("Connect to your server").assertIsDisplayed()
    }

    @Test fun `pairing screen opens from setup and cancels back`() {
        start(demo = false)
        rule.onNodeWithText("Pair with a code").performClick()
        settle()
        rule.onNodeWithText("Pair this phone").assertIsDisplayed()
        rule.onNodeWithText("Cancel").performClick()
        settle()
        rule.onNodeWithText("Connect to your server").assertIsDisplayed()
    }

    @Test fun `overview shows equity and engine controls`() {
        start()
        rule.onNodeWithText("What you have").assertIsDisplayed()
        scrollTo("Kill switch")
        rule.onNodeWithText("Kill switch").assertIsDisplayed()
    }

    @Test fun `positions history activity and money tabs render`() {
        start()
        tab("Positions")
        rule.onAllNodesWithText(" held", substring = true).onFirst().assertIsDisplayed()
        tab("History")
        rule.onNodeWithText("Trades").assertIsDisplayed()
        rule.onNodeWithText("Day by day").performClick()
        settle()
        tab("Activity")
        rule.onAllNodesWithText("Why?").onFirst().assertExists()
        tab("Money")
        scrollTo("Withdraw")
        rule.onNodeWithText("Deposit").assertExists()
        rule.onNodeWithText("Withdraw").assertExists()
    }

    @Test fun `pause asks first, then pauses`() {
        val vm = start()
        scrollTo("Pause")
        rule.onNodeWithText("Pause").performSemanticsAction(SemanticsActions.OnClick) // may sit under the nav bar
        settle()
        rule.onNodeWithText("Pause trading?").assertExists()
        rule.onNode(hasText("Pause") and hasClickAction() and hasAnyAncestor(isDialog())).performClick()
        settle()
        assertEquals(true, vm.state.value.snapshot?.status?.paused)
    }

    // Dialogs that contain a text field (kill switch, transfers) never go idle under Robolectric:
    // the field keeps recomposing as window focus moves between the dialog and the activity.
    // Their flows are driven through the same view model the buttons call, on the demo server.

    @Test fun `kill needs the typed word, then closes everything`() {
        val vm = start()
        vm.kill("kill")
        settle()
        assertTrue(vm.state.value.snapshot?.status?.paused != true) // wrong word: nothing happens
        vm.kill("KILL")
        settle()
        assertTrue(vm.state.value.snapshot?.status?.paused == true)
        scrollTo("Resume")
        rule.onNodeWithText("Resume").performClick() // resuming asks for biometrics
        settle()
        assertEquals(listOf("Resume trading"), prompts)
        assertTrue(vm.state.value.snapshot?.status?.paused == false)
    }

    @Test fun `why sheet explains a trade`() {
        val vm = start()
        tab("History")
        rule.onAllNodesWithText("Why?").onFirst().performClick()
        settle()
        assertTrue(vm.state.value.why is WhyState.Loaded)
        rule.onAllNodesWithText("Why ", substring = true).onFirst().assertExists()
    }

    @Test fun `practice deposit goes through every step`() {
        val vm = start(render = false) // the transfer dialogs hold text fields (see above)
        vm.startTransfer("deposit")
        vm.editTransfer(amount = "250")
        vm.submitTransferRequest()
        settle()
        assertTrue(vm.state.value.transfer is TransferFlow.AwaitingBiometric)
        vm.onTransferBiometricPassed()
        vm.editConfirmation("249")
        vm.confirmTransfer()
        settle()
        assertTrue((vm.state.value.transfer as TransferFlow.ConfirmAmount).error != null) // wrong amount refused
        vm.editConfirmation("250")
        vm.confirmTransfer()
        settle()
        assertTrue(vm.state.value.transfer is TransferFlow.Done)
        vm.dismissTransfer()
        settle()
        assertTrue(vm.state.value.snapshot?.funding?.let { true } ?: false)
    }

    @Test fun `trading limits open from overview, lower at once, raise later`() {
        val vm = start()
        scrollTo("Trading limits")
        rule.onNodeWithText("Trading limits").performClick()
        settle()
        rule.onAllNodesWithText("Largest single order").onFirst().assertExists()
        vm.changeLimit("max_order_value", 5_000.0)          // lower: applies now
        settle()
        val order = { vm.state.value.limits!!.data!!.limits.first { it.field == "max_order_value" } }
        assertEquals(5_000.0, order().value, 0.0)
        vm.changeLimit("max_order_value", 20_000.0)         // raise: pending (the UI asks for biometrics first)
        settle()
        assertEquals(5_000.0, order().value, 0.0)
        assertEquals(20_000.0, order().pending!!.value, 0.0)
        rule.onNodeWithText("Cancel the increase").assertExists()
        vm.cancelPendingLimit("max_order_value")
        settle()
        assertEquals(null, order().pending)
    }

    @Test fun `strategies screen shows stages and approves a step up`() {
        val vm = start()
        scrollTo("Strategies")
        rule.onNodeWithText("Strategies").performClick()
        settle()
        rule.onNodeWithText("Trend following (TSMOM)").assertExists()
        vm.openStrategy("tsmom")
        settle()
        rule.onNodeWithText("Ask to step up to Live (small)").assertExists().performClick()
        settle()
        val pending = vm.state.value.promotion!!.strategies!!.first { it.id == "tsmom" }.request!!
        rule.onNodeWithText("Approve step up to Live (small)").assertExists()
        // Live steps go through the typed-LIVE dialog (a text field, see above), then biometrics.
        vm.approvePromotion("tsmom", pending)
        settle()
        assertEquals("live-small", vm.state.value.promotion!!.strategies!!.first { it.id == "tsmom" }.stage)
    }

    @Test fun `account switcher shows another book and execution quality`() {
        val vm = start()
        rule.onNodeWithText("Account: Paper (demo) ▾").assertExists()
        scrollTo("Execution quality")
        rule.onNodeWithText("Execution quality (30 days)").assertExists()
        vm.selectBook("alpaca:demo-live")
        settle()
        assertEquals(5_120.0, vm.state.value.snapshot!!.account.equity, 0.0)
        assertEquals("live", vm.state.value.snapshot!!.account.mode)
        vm.selectBook("paper:demo") // the default book is the same as "this engine"
        settle()
        assertEquals(null, vm.state.value.book)
        assertEquals(104_870.15, vm.state.value.snapshot!!.account.equity, 0.0)
    }

    @Test fun `settings shows alerts and update options`() {
        start()
        rule.onNodeWithText("Settings").performClick()
        settle()
        rule.onNodeWithText("Phone alerts").assertExists()
        rule.onNodeWithText("Check for updates daily").assertExists()
        rule.onNodeWithText("Check for updates now").assertExists()
        rule.onNodeWithText("Leave demo mode").assertExists()
    }

    @Test fun `update dialog shows each state`() {
        val manifest = UpdateManifest(
            "com.devalfie.tradingai", 11, "1.0.1",
            "https://github.com/devalfie/trading-ai/releases/download/android-v1.0.1/a.apk",
            "a".repeat(64), 12_300_000, "b".repeat(64), notes = "Fixes",
        )
        var state: UpdateUi by androidx.compose.runtime.mutableStateOf<UpdateUi>(UpdateUi.Available(manifest))
        var installs = 0
        rule.setContent {
            TradingTheme { UpdateDialog(state, "1.0.0", onInstall = { installs++ }, onOpenPermission = {}, onDismiss = {}) }
        }
        rule.onNodeWithText("Version 1.0.1 (you have 1.0.0), 12.3 MB.").assertIsDisplayed()
        rule.onNodeWithText("Install").performClick()
        assertEquals(1, installs)
        state = UpdateUi.NeedsPermission(manifest)
        rule.onNodeWithText("Open setting").assertIsDisplayed()
        state = UpdateUi.Blocked("signed with a different key")
        rule.onNodeWithText("signed with a different key").assertIsDisplayed()
        rule.onAllNodesWithText("Install").assertCountEquals(0)
        state = UpdateUi.UpToDate
        rule.onNodeWithText("Up to date").assertIsDisplayed()
    }

}
