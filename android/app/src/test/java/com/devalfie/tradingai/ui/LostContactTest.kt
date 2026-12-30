package com.devalfie.tradingai.ui

import android.os.Looper
import androidx.test.core.app.ApplicationProvider
import com.devalfie.tradingai.data.DemoRepository
import com.devalfie.tradingai.data.Snapshot
import com.devalfie.tradingai.data.TradingRepository
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.Shadows.shadowOf
import org.robolectric.annotation.Config
import java.io.IOException
import java.time.Duration

@RunWith(RobolectricTestRunner::class)
@Config(sdk = [35])
class LostContactTest {
    private class Flaky(private val demo: DemoRepository = DemoRepository()) : TradingRepository by demo {
        var down = false
        override suspend fun snapshot(equityRange: String, book: String?): Snapshot =
            if (down) throw IOException("refused") else demo.snapshot(equityRange, book)
    }

    private fun pass(seconds: Long) = shadowOf(Looper.getMainLooper()).idleFor(Duration.ofSeconds(seconds))

    /** The computer is away only while the page reloads, and answers every poll. */
    @Test fun aWarningFromAReloadClearsOnceTheComputerAnswers() {
        val vm = AppViewModel(ApplicationProvider.getApplicationContext())
        vm.onUnlocked()
        vm.useDemo()
        pass(2)
        val server = Flaky()
        vm.repository = server

        server.down = true
        vm.refresh()
        pass(2)
        assertNotNull(vm.state.value.error)

        server.down = false
        pass(20)
        assertNull(vm.state.value.error)
    }
}
