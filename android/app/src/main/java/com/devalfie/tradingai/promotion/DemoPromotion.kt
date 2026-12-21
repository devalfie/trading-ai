package com.devalfie.tradingai.promotion

import kotlinx.coroutines.delay
import java.time.Instant
import java.util.UUID

/** Made-up strategies so the promotion screen can be tried before the server offers it. */
class DemoPromotion(private val clock: () -> Instant = Instant::now) : PromotionApi {
    private var strategies = listOf(
        StrategyDto("tsmom", "Trend following (TSMOM)", stage = "paper", nextStage = "live-small", capitalCap = null, gatesPassed = 6, gatesTotal = 6),
        StrategyDto("meanrev", "Mean reversion", stage = "shadow", nextStage = "paper", gatesPassed = 3, gatesTotal = 5),
        StrategyDto("composite", "ML composite", stage = "live-small", nextStage = "live-full", capitalCap = 0.05, gatesPassed = 4, gatesTotal = 6),
    )

    private fun gatesFor(s: StrategyDto): List<GateDto> = when (s.id) {
        "tsmom" -> listOf(
            GateDto("days", "Days of paper trading", 31.0, 28.0, unit = "days", passed = true),
            GateDto("trades", "Trades", 64.0, 40.0, unit = "count", passed = true),
            GateDto("psr", "Probability Sharpe > 0", 0.97, 0.95, unit = "ratio", passed = true),
            GateDto("drawdown", "Worst drawdown", 0.042, 0.08, comparison = "lte", unit = "ratio", passed = true),
            GateDto("tracking", "Paper vs simulation gap", 0.006, 0.01, comparison = "lte", unit = "ratio", passed = true),
            GateDto("costs", "Costs within budget", 0.0011, 0.002, comparison = "lte", unit = "ratio", passed = true),
        )
        "meanrev" -> listOf(
            GateDto("days", "Days in shadow", 12.0, 14.0, unit = "days", passed = false),
            GateDto("signals", "Signals logged", 210.0, 100.0, unit = "count", passed = true),
            GateDto("psr", "Probability Sharpe > 0", 0.81, 0.90, unit = "ratio", passed = false),
            GateDto("drift", "Model drift (PSI)", 0.07, 0.2, comparison = "lte", passed = true),
            GateDto("costs", "Costs within budget", 0.0015, 0.002, comparison = "lte", unit = "ratio", passed = true),
        )
        else -> listOf(
            GateDto("days", "Days at live-small", 9.0, 56.0, unit = "days", passed = false),
            GateDto("trades", "Trades", 18.0, 60.0, unit = "count", passed = false),
            GateDto("psr", "Probability Sharpe > 0", 0.96, 0.95, unit = "ratio", passed = true),
            GateDto("drawdown", "Worst drawdown", 0.011, 0.06, comparison = "lte", unit = "ratio", passed = true),
            GateDto("tracking", "Live vs paper gap", 0.004, 0.01, comparison = "lte", unit = "ratio", passed = true),
            GateDto("costs", "Costs within budget", 0.0012, 0.002, comparison = "lte", unit = "ratio", passed = true),
        )
    }

    override suspend fun strategies(): List<StrategyDto> {
        delay(200)
        return strategies
    }

    override suspend fun gates(strategyId: String): GatesDto {
        delay(200)
        val s = find(strategyId)
        val gates = gatesFor(s)
        return GatesDto(s.id, s.stage, s.nextStage, gates, ready = s.nextStage != null && gates.all { it.passed })
    }

    override suspend fun requestPromotion(strategyId: String): PromotionRequestDto {
        delay(300)
        val s = find(strategyId)
        val next = s.nextStage ?: error("Already at the last stage")
        require(gatesFor(s).all { it.passed }) { "Not every gate has passed yet" }
        val r = PromotionRequestDto(UUID.randomUUID().toString(), s.stage, next, "pending", clock().toString(), "demo")
        update(s.copy(request = r))
        return r
    }

    override suspend fun approve(strategyId: String, request: PromotionRequestDto): StrategyDto {
        delay(300)
        val s = find(strategyId)
        check(s.request?.requestId == request.requestId) { "That request is no longer open" }
        val idx = STAGES.indexOf(request.toStage)
        val updated = s.copy(
            stage = request.toStage, nextStage = STAGES.getOrNull(idx + 1), request = null,
            capitalCap = if (request.toStage == "live-small") 0.05 else null, gatesPassed = 0,
        )
        update(updated)
        return updated
    }

    override suspend fun reject(strategyId: String, request: PromotionRequestDto, reason: String): StrategyDto {
        delay(300)
        val updated = find(strategyId).copy(request = null)
        update(updated)
        return updated
    }

    private fun find(id: String) = strategies.first { it.id == id }

    private fun update(s: StrategyDto) {
        strategies = strategies.map { if (it.id == s.id) s else it }
    }
}
