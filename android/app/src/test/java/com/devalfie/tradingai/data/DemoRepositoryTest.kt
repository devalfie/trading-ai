package com.devalfie.tradingai.data

import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test

/** The demo has to behave like the server so the flows can be practised safely. */
class DemoRepositoryTest {
    @Test fun withdrawalNeedsMatchingAmount() = runBlocking {
        val repo = DemoRepository()
        val created = repo.funding.requestTransfer("withdrawal", "100.00", "ba_demo_main", "key-1")
        try {
            repo.funding.confirmTransfer(created.transfer.transferId, created.challenge, "10.00")
            fail("wrong amount should be refused")
        } catch (e: ApiException) {
            assertEquals("confirmation_mismatch", e.code)
        }
        val done = repo.funding.confirmTransfer(created.transfer.transferId, created.challenge, "100")
        assertEquals("settled", done.status)
    }

    @Test fun sameIdempotencyKeyReturnsSameTransfer() = runBlocking {
        val repo = DemoRepository()
        val a = repo.funding.requestTransfer("deposit", "50.00", "ba_demo_main", "same")
        val b = repo.funding.requestTransfer("deposit", "50.00", "ba_demo_main", "same")
        assertEquals(a.transfer.transferId, b.transfer.transferId)
    }

    @Test fun killClosesPositionsAndResumeClears() = runBlocking {
        val repo = DemoRepository()
        val status = repo.controls.kill("KILL", "test")
        assertTrue(status.paused)
        assertTrue(repo.snapshot().positions.isEmpty())
        val before = Insights.newestActivityId(repo.activity())!!
        repo.controls.resume()
        val newer = repo.activity(afterId = before)
        assertEquals("resume", newer.single().kind)
    }
}
