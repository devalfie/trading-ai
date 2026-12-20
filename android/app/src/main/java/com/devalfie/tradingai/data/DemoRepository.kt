package com.devalfie.tradingai.data

import kotlinx.coroutines.delay

/**
 * Made-up figures so the app can be opened and tried before the server's
 * mobile API exists. The UI labels this mode clearly as demo data.
 */
class DemoRepository : TradingRepository {
    override suspend fun snapshot(): Snapshot {
        delay(400)
        return Snapshot(
            account = AccountSummary(
                accountId = "demo",
                cash = 61_250.40,
                equity = 104_870.15,
                buyingPower = 122_500.80,
                totalPnl = 4_870.15,
                dailyPnl = -312.60,
                currentDrawdown = 0.021,
                mode = "paper",
                asOf = "2026-12-19T21:00:00Z",
            ),
            positions = listOf(
                PositionDto("AAPL", "buy", 50.0, 228.10, 236.45, 11_822.50, 417.50, 219.0, 251.0, "2026-12-11T14:31:00Z"),
                PositionDto("MSFT", "buy", 30.0, 452.00, 447.20, 13_416.00, -144.00, 438.0, 480.0, "2026-12-15T15:02:00Z"),
                PositionDto("SPY", "sell", 25.0, 611.30, 607.90, 15_197.50, 85.00, 622.0, 590.0, "2026-12-18T19:45:00Z"),
            ),
            trades = listOf(
                TradeDto("t-1004", "NVDA", "buy", 40.0, 141.20, 148.75, "2026-12-16T14:35:00Z", "2026-12-18T16:10:00Z", 298.40, 0.0528, "ensemble"),
                TradeDto("t-1003", "TSLA", "sell", 15.0, 402.10, 409.80, "2026-12-12T15:00:00Z", "2026-12-13T18:22:00Z", -119.30, -0.0198, "ensemble"),
                TradeDto("t-1002", "AMZN", "buy", 60.0, 214.00, 219.35, "2026-12-08T14:40:00Z", "2026-12-11T20:55:00Z", 316.20, 0.0246, "ensemble"),
            ),
        )
    }
}
