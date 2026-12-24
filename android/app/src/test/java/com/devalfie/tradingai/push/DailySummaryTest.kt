package com.devalfie.tradingai.push

import com.devalfie.tradingai.data.DemoRepository
import com.devalfie.tradingai.data.NoticeDto
import com.devalfie.tradingai.data.NoticesDto
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.time.Instant

class DailySummaryTest {
    private val demo = runBlocking { DemoRepository().snapshot("1d") }
    private val snapshot = demo.copy(account = demo.account.copy(asOf = "2026-12-23T21:29:00Z"))
    private val wednesdayEvening = Instant.parse("2026-12-23T21:30:00Z") // 16:30 in New York

    @Test fun saysWhatYouHaveAndThatNothingNeedsYou() {
        val (day, alert) = AlertRules.dailySummary(snapshot, null, wednesdayEvening)!!
        assertEquals("2026-12-23", day)
        assertTrue(alert.title, alert.title.startsWith("Today: "))
        assertTrue(alert.text, alert.text.endsWith("Nothing needs you."))
        assertTrue("no amounts on the lock screen", '$' !in alert.publicText)
    }

    @Test fun namesWhatNeedsALook() {
        val worried = snapshot.copy(notices = NoticesDto(listOf(NoticeDto("drift", title = "Trading has drifted"))))
        assertTrue(AlertRules.dailySummary(worried, null, wednesdayEvening)!!.second.text.contains("Trading has drifted"))
    }

    @Test fun doesNotReassureWhenNotEverythingLoaded() {
        val partial = snapshot.copy(notices = null)
        assertTrue(!AlertRules.dailySummary(partial, null, wednesdayEvening)!!.second.text.contains("Nothing needs you"))
    }

    @Test fun neverCallsOldFiguresTodays() {
        val old = snapshot.copy(account = snapshot.account.copy(asOf = "2026-12-22T21:29:00Z"))
        assertNull(AlertRules.dailySummary(old, null, wednesdayEvening))
    }

    @Test fun doesNotSayAllIsWellWhenTheEngineIsNotAnswering() {
        val text = AlertRules.dailySummary(snapshot, null, wednesdayEvening, engineAnswers = false)!!.second.text
        assertTrue(text, "not answering" in text && "Nothing needs you" !in text)
    }

    @Test fun onceADayAfterTheCloseOnWeekdays() {
        assertNull(AlertRules.dailySummary(snapshot, "2026-12-23", wednesdayEvening))
        assertNull(AlertRules.dailySummary(snapshot, null, Instant.parse("2026-12-23T20:00:00Z"))) // still open
        assertNull(AlertRules.dailySummary(snapshot, null, Instant.parse("2026-12-24T00:30:00Z"))) // UTC day has turned
        assertNull(AlertRules.dailySummary(snapshot, null, Instant.parse("2026-12-26T21:30:00Z"))) // Saturday
    }
}
