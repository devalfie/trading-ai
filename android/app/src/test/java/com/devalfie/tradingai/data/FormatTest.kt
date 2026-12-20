package com.devalfie.tradingai.data

import org.junit.Assert.assertEquals
import org.junit.Test
import java.time.ZoneOffset
import java.util.Locale

class FormatTest {
    @Test fun signedMoneyShowsSign() {
        assertEquals("+$12.50", Format.signedMoney(12.5, "USD", Locale.US))
        assertEquals("-$3.00", Format.signedMoney(-3.0, "USD", Locale.US))
    }

    @Test fun percentHasSignAndTwoDecimals() {
        assertEquals("+5.28%", Format.percent(0.0528))
        assertEquals("-1.98%", Format.percent(-0.0198))
    }

    @Test fun quantityDropsTrailingZeros() {
        assertEquals("50", Format.quantity(50.0))
        assertEquals("0.25", Format.quantity(0.25))
    }

    @Test fun badTimestampFallsBackToRawText() {
        assertEquals("not-a-date", Format.timestamp("not-a-date", ZoneOffset.UTC))
        assertEquals("—", Format.timestamp(null, ZoneOffset.UTC))
    }

    @Test fun activityKindsIncludeExitAndFunding() {
        assertEquals("Stop / target hit", Format.activityKind("exit"))
        assertEquals("Money", Format.activityKind("funding"))
        assertEquals("Something new", Format.activityKind("something_new"))
    }
}
