package com.devalfie.tradingai.explain

import com.devalfie.tradingai.data.ApiClient
import com.devalfie.tradingai.data.DemoRepository
import kotlinx.coroutines.runBlocking
import org.junit.Assert.assertEquals
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

class ExplanationTest {
    /** Verbatim example from explanations-contract.md (phase 2 W4). */
    private val example = """
{
  "explanation_id": "tai-3f2a",
  "trade_id": "fill-9:close",
  "order_id": "8c1e...",
  "created_at": "2026-12-18T15:30:02+00:00",
  "format": 1,
  "symbol": "AAPL",
  "side": "buy",
  "action": "buy",
  "headline": "Bought 10 AAPL because 2 of 3 signals pointed up (72% confidence).",
  "confidence": 0.72,
  "confidence_label": "high",
  "regime": "trending_bull",
  "regime_text": "The market was trending up.",
  "reasons": [
    {
      "source": "RSI",
      "direction": "up",
      "strength": 0.8,
      "text": "RSI=28 (oversold)"
    },
    {
      "source": "MACD",
      "direction": "up",
      "strength": 0.6,
      "text": "MACD crossed above signal line"
    },
    {
      "source": "Sentiment",
      "direction": "neutral",
      "strength": 0.3,
      "text": "News flow mixed"
    }
  ],
  "risk": {
    "quantity": 10,
    "entry_price": 100.0,
    "stop_loss": 95.0,
    "take_profit": 110.0,
    "risk_reward": 2.0,
    "adjustments": []
  },
  "risk_text": [
    "Entered near 100.00.",
    "If the price falls to 95.00, the position is closed to limit the loss.",
    "If the price reaches 110.00, the position is closed to take the profit.",
    "The possible gain was about 2.0 times the possible loss."
  ],
  "strategy_id": "composite",
  "signal_at": "2026-12-18T15:30:00+00:00",
  "exit": {
    "kind": "stop",
    "text": "Closed because the price hit the stop-loss, which limits the loss.",
    "price": 94.8,
    "at": "2026-12-19T14:05:00+00:00",
    "net_pnl": -52.0
  }
}
"""

    @Test fun decodesContractExample() {
        val e = ApiClient.json.decodeFromString(Explanation.serializer(), example)
        assertEquals("tai-3f2a", e.explanationId)
        assertEquals("AAPL", e.symbol)
        assertEquals(3, e.reasons.size)
        assertEquals("up", e.reasons.first().direction)
        assertEquals(95.0, e.risk!!.stopLoss!!, 0.0)
        assertEquals(4, e.riskText.size)
        assertEquals("stop", e.exit!!.kind)
        assertEquals(-52.0, e.exit!!.netPnl!!, 0.0)
    }

    @Test fun orderExplanationHasNoExitAndToleratesNullsAndNewKeys() {
        val e = ApiClient.json.decodeFromString(
            Explanation.serializer(),
            """{"explanation_id":"x","trade_id":null,"order_id":null,"created_at":null,"format":1,"symbol":"MSFT",
               "side":"sell","action":"sell_short","headline":"h","confidence":0.4,"confidence_label":"low","regime":"r",
               "regime_text":"t","reasons":[],"risk":{"quantity":5,"entry_price":null,"stop_loss":null,"take_profit":null,
               "risk_reward":null,"adjustments":[]},"risk_text":[],"strategy_id":null,"signal_at":null,"exit":null,"future_key":1}""",
        )
        assertNull(e.exit)
        assertNull(e.risk!!.entryPrice)
        assertEquals("sell_short", e.action)
    }

    @Test fun displayHelpers() {
        assertEquals("↑ up", ExplainText.direction("up"))
        assertEquals("– neutral", ExplainText.direction("sideways"))
        assertEquals("Stopped out", ExplainText.exitTitle("stop"))
        assertEquals("Closed", ExplainText.exitTitle("weird"))
        assertEquals(1f, ExplainText.strengthFraction(7.0))
        assertEquals(0f, ExplainText.strengthFraction(-1.0))
        val e = ApiClient.json.decodeFromString(Explanation.serializer(), example)
        assertEquals("72% (high)", ExplainText.confidence(e))
    }

    @Test fun demoHasExplanationsForItsButtons() = runBlocking {
        val repo = DemoRepository()
        val snap = repo.snapshot()
        snap.trades.mapNotNull { it.explanationId }.forEach { id ->
            val tradeId = snap.trades.first { it.explanationId == id }.tradeId
            assertTrue("demo trade $tradeId has an explanation", repo.explanation(tradeId = tradeId) != null)
        }
        repo.activity().mapNotNull { it.explanationId }.forEach { assertTrue(repo.explanation(orderId = it) != null) }
        assertNull(repo.explanation(tradeId = "t-1002"))
    }
}
