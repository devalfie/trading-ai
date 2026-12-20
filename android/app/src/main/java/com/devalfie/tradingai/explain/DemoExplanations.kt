package com.devalfie.tradingai.explain

/** Made-up explanations for demo mode, shaped like the server's (explanations-contract.md). */
object DemoExplanations {
    private val all = listOf(
        Explanation(
            explanationId = "tai-demo-nvda", tradeId = "t-1004", symbol = "NVDA", side = "buy", action = "buy",
            headline = "Bought 40 NVDA because 3 of 4 signals pointed up (74% confidence).",
            confidence = 0.74, confidenceLabel = "high", regime = "trending_bull", regimeText = "The market was trending up.",
            reasons = listOf(
                Reason("MACD", "up", 0.8, "MACD crossed above its signal line"),
                Reason("Trend", "up", 0.7, "Price above the 50-day average"),
                Reason("RSI", "up", 0.5, "RSI=41, room to rise"),
                Reason("Sentiment", "neutral", 0.2, "News flow mixed"),
            ),
            risk = RiskSizing(40.0, 141.20, 136.0, 151.0, 1.9),
            riskText = listOf(
                "Entered near 141.20.",
                "If the price falls to 136.00, the position is closed to limit the loss.",
                "If the price reaches 151.00, the position is closed to take the profit.",
                "The possible gain was about 1.9 times the possible loss.",
            ),
            strategyId = "composite", signalAt = "2026-12-16T14:34:00Z",
            exit = ExitReason("signal", "Closed because the signals turned against the trade.", 148.75, "2026-12-18T16:10:00Z", 298.40),
        ),
        Explanation(
            explanationId = "tai-demo-tsla", tradeId = "t-1003", symbol = "TSLA", side = "sell", action = "sell_short",
            headline = "Sold 15 TSLA short because 2 of 3 signals pointed down (58% confidence).",
            confidence = 0.58, confidenceLabel = "medium", regime = "high_volatility", regimeText = "The market was swinging a lot.",
            reasons = listOf(
                Reason("RSI", "down", 0.7, "RSI=74 (overbought)"),
                Reason("Bollinger", "down", 0.5, "Price above the upper band"),
                Reason("Trend", "up", 0.4, "Longer trend still up"),
            ),
            risk = RiskSizing(15.0, 402.10, 410.0, 385.0, 2.2, listOf("Size halved because volatility was high.")),
            riskText = listOf(
                "Entered near 402.10.",
                "If the price rises to 410.00, the position is closed to limit the loss.",
                "If the price falls to 385.00, the position is closed to take the profit.",
            ),
            strategyId = "composite", signalAt = "2026-12-12T14:59:00Z",
            exit = ExitReason("stop", "Closed because the price hit the stop-loss, which limits the loss.", 409.80, "2026-12-13T18:22:00Z", -119.30),
        ),
        Explanation(
            explanationId = "tai-demo-aapl", orderId = "tai-demo-aapl", symbol = "AAPL", side = "buy", action = "buy",
            headline = "Bought 50 AAPL because 2 of 3 signals pointed up (71% confidence).",
            confidence = 0.71, confidenceLabel = "high", regimeText = "The market was trending up.",
            reasons = listOf(Reason("RSI", "up", 0.8, "RSI=28 (oversold)"), Reason("MACD", "up", 0.6, "MACD crossed above signal line")),
            riskText = listOf("Entered near 228.10.", "If the price falls to 219.00, the position is closed to limit the loss."),
            strategyId = "composite",
        ),
    )

    fun find(id: String): Explanation? = all.firstOrNull { it.explanationId == id || it.tradeId == id || it.orderId == id }
}
