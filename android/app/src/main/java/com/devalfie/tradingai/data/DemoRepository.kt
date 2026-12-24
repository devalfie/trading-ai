package com.devalfie.tradingai.data

import kotlinx.coroutines.delay
import kotlinx.serialization.json.JsonPrimitive
import java.time.Instant
import java.time.LocalDate
import java.time.ZoneOffset
import java.time.temporal.ChronoUnit
import java.util.UUID
import kotlin.math.PI
import kotlin.math.sin

/**
 * Made-up figures so every screen can be tried without a server. Controls and funding work
 * against in-memory state (pause, kill, a simulated transfer with a challenge) so the flows
 * can be practised safely. The UI labels this mode clearly as demo data.
 */
class DemoRepository(private val clock: () -> Instant = Instant::now) : TradingRepository {

    private var status = StatusDto(
        paused = false, mode = "paper", symbols = listOf("AAPL", "MSFT", "NVDA", "SPY", "TSLA", "AMZN"),
        controlsEnabled = true, reconciliationOk = true,
    )
    private var killed = false
    private val activity = mutableListOf<ActivityEntry>()
    private var nextActivityId = 1L
    private val transfers = mutableListOf<Transfer>()
    private val challenges = mutableMapOf<String, Pair<String, String>>() // id → (challenge, amount)
    private val byIdempotencyKey = mutableMapOf<String, String>()
    private var availableCents = 2_500_00L
    private var limits = listOf(
        com.devalfie.tradingai.controls.LimitDto("max_order_value", "Largest single order", "money", "Biggest order value the engine may send.", 25_000.0, 25_000.0),
        com.devalfie.tradingai.controls.LimitDto("max_position_value", "Largest position", "money", "Biggest value one symbol may reach after an order.", 50_000.0, 50_000.0),
        com.devalfie.tradingai.controls.LimitDto("max_gross_exposure", "Total exposure", "ratio", "Sum of all position values as a share of equity.", 1.0, 1.0),
        com.devalfie.tradingai.controls.LimitDto("max_orders_per_day", "Orders per day", "count", "New orders allowed per day.", 200.0, 200.0),
        com.devalfie.tradingai.controls.LimitDto("max_orders_per_minute", "Orders per minute", "count", "New orders allowed per minute.", 10.0, 10.0),
        com.devalfie.tradingai.controls.LimitDto("daily_loss_limit_pct", "Daily loss stop", "ratio", "Pause when equity is down this much on the day.", 0.03, 0.03),
        com.devalfie.tradingai.controls.LimitDto("max_drawdown_pct", "Drawdown stop", "ratio", "Pause when equity is this far below its peak.", 0.10, 0.10),
    )

    override suspend fun limits(): com.devalfie.tradingai.controls.LimitsDto {
        delay(200)
        val now = clock()
        limits = limits.map { l ->
            val p = l.pending
            if (p != null && p.effectiveAt != null && !Instant.parse(p.effectiveAt).isAfter(now)) l.copy(value = p.value, pending = null) else l
        }
        return com.devalfie.tradingai.controls.LimitsDto(limits, loosenDelayMinutes = 60)
    }

    init {
        val now = clock()
        log(now.minus(95, ChronoUnit.MINUTES), "signal", "info", "BUY signal AAPL (confidence 0.71)", "AAPL")
        activity.add(0, ActivityEntry(nextActivityId++, now.minus(94, ChronoUnit.MINUTES).toString(), "order", "info", "Filled BUY 50 AAPL @ 228.10", "AAPL", explanationId = "tai-demo-aapl"))
        log(now.minus(60, ChronoUnit.MINUTES), "blocked", "warning", "Blocked BUY 300 TSLA: order value 120,000.00 exceeds 25,000.00", "TSLA")
        log(now.minus(20, ChronoUnit.MINUTES), "order", "info", "Take-profit set for MSFT at 480.00", "MSFT")
        transfers += Transfer(
            "tr_demo1", "deposit", 5_000.0, "USD", "ba_demo_main", "settled",
            now.minus(9, ChronoUnit.DAYS).toString(), now.minus(8, ChronoUnit.DAYS).toString(), provider = "simulated",
            settledBy = "auto", matchedActivityId = "act_demo_7731",
        )
        transfers += Transfer(
            "tr_demo0", "deposit", 1_000.0, "USD", "external", "settled",
            now.minus(20, ChronoUnit.DAYS).toString(), now.minus(20, ChronoUnit.DAYS).toString(), provider = "external",
            settledBy = "auto", matchedActivityId = "act_demo_5120",
        )
    }

    private fun log(at: Instant, kind: String, level: String, message: String, symbol: String? = null) {
        activity.add(0, ActivityEntry(nextActivityId++, at.toString(), kind, level, message, symbol))
    }

    override val promotion: com.devalfie.tradingai.promotion.PromotionApi = com.devalfie.tradingai.promotion.DemoPromotion(clock)

    override val controls: EngineControls = object : EngineControls {
        override suspend fun pause(reason: String): StatusDto {
            delay(300)
            status = status.copy(paused = true, pauseReason = reason, pausedAt = clock().toString())
            log(clock(), "pause", "warning", "Paused from phone: $reason")
            return status
        }

        override suspend fun resume(): StatusDto {
            delay(300)
            killed = false
            status = status.copy(paused = false, pauseReason = null, pausedAt = null, riskHalted = false)
            log(clock(), "resume", "info", "Resumed from phone")
            return status
        }

        override suspend fun kill(confirm: String, reason: String): StatusDto {
            delay(500)
            if (confirm != "KILL") throw ApiException(400, "Confirm must be \"KILL\"")
            killed = true
            status = status.copy(paused = true, pauseReason = "KILL: $reason", pausedAt = clock().toString())
            log(clock(), "kill", "critical", "KILL SWITCH: closing all positions ($reason)")
            return status
        }

        override suspend fun changeLimits(changes: Map<String, Double>): com.devalfie.tradingai.controls.LimitChangesDto {
            delay(300)
            val now = clock()
            val results = changes.map { (field, new) ->
                val l = limits.firstOrNull { it.field == field } ?: throw ApiException(422, "Unknown limit $field")
                if (new <= 0 || new > l.ceiling) throw ApiException(422, "${l.label}: above the server's ceiling")
                if (new <= l.value) {
                    limits = limits.map { if (it.field == field) it.copy(value = new, pending = null) else it }
                    log(now, "limits", "info", "${l.label} tightened from phone")
                    com.devalfie.tradingai.controls.LimitChangeDto(field, l.value, new, if (new < l.value || l.pending != null) "applied" else "unchanged")
                } else {
                    val at = now.plus(60, ChronoUnit.MINUTES).toString()
                    limits = limits.map { if (it.field == field) it.copy(pending = com.devalfie.tradingai.controls.PendingDto(new, at, "demo")) else it }
                    log(now, "limits", "warning", "${l.label} will loosen in 60 minutes (requested from phone)")
                    com.devalfie.tradingai.controls.LimitChangeDto(field, l.value, new, "pending", at)
                }
            }
            return com.devalfie.tradingai.controls.LimitChangesDto(results, limits)
        }

        override suspend fun cancelPendingLimit(field: String) {
            delay(200)
            limits = limits.map { if (it.field == field) it.copy(pending = null) else it }
        }
    }

    override val funding: FundingActions = object : FundingActions {
        override suspend fun requestTransfer(direction: String, amount: String, bankAccountId: String, idempotencyKey: String): TransferCreated {
            delay(400)
            byIdempotencyKey[idempotencyKey]?.let { id ->
                val existing = transfers.first { it.transferId == id }
                val challenge = challenges[id]?.first
                    ?: throw ApiException(409, "Transfer $id is already ${existing.status}")
                return TransferCreated(existing, challenge)
            }
            val cents = (amount.toBigDecimal() * 100.toBigDecimal()).toLong()
            if (direction == "withdrawal" && cents > availableCents) {
                throw ApiException(422, "Not enough cash: you can withdraw up to ${availableCents / 100.0}", "insufficient_cash")
            }
            val now = clock()
            val t = Transfer(
                transferId = "tr_" + UUID.randomUUID().toString().take(8), direction = direction,
                amount = cents / 100.0, bankAccountId = bankAccountId, status = "awaiting_confirmation",
                createdAt = now.toString(), updatedAt = now.toString(),
                confirmBy = now.plus(10, ChronoUnit.MINUTES).toString(), provider = "simulated",
            )
            transfers.add(0, t)
            val challenge = UUID.randomUUID().toString()
            challenges[t.transferId] = challenge to amount
            byIdempotencyKey[idempotencyKey] = t.transferId
            return TransferCreated(t, challenge)
        }

        override suspend fun confirmTransfer(transferId: String, challenge: String, amount: String): Transfer {
            delay(400)
            val (expected, expectedAmount) = challenges[transferId]
                ?: throw ApiException(409, "Transfer is not waiting for confirmation", "not_awaiting_confirmation")
            if (challenge != expected) throw ApiException(403, "Confirmation challenge doesn't match", "confirmation_mismatch")
            if (!Money.sameAmount(expectedAmount, amount)) {
                throw ApiException(403, "The amount you typed doesn't match the request", "confirmation_mismatch")
            }
            challenges.remove(transferId)
            return update(transferId) { t ->
                val cents = (t.amount * 100).toLong()
                availableCents += if (t.direction == "deposit") cents else -cents
                log(clock(), "order", "info", "${t.direction.replaceFirstChar { it.uppercase() }} of ${t.amount} settled (demo)")
                t.copy(status = "settled", confirmBy = null, settledBy = "auto", matchedActivityId = "act_demo_" + t.transferId.takeLast(4))
            }
        }

        override suspend fun cancelTransfer(transferId: String): Transfer {
            delay(200)
            challenges.remove(transferId)
            return update(transferId) { it.copy(status = "cancelled", confirmBy = null) }
        }
    }

    private fun update(id: String, change: (Transfer) -> Transfer): Transfer {
        val i = transfers.indexOfFirst { it.transferId == id }
        if (i < 0) throw ApiException(404, "No such transfer", "unknown_transfer")
        val updated = change(transfers[i]).copy(updatedAt = clock().toString())
        transfers[i] = updated
        return updated
    }

    override suspend fun status(): StatusDto = status

    override suspend fun explanation(tradeId: String?, orderId: String?): com.devalfie.tradingai.explain.Explanation? {
        delay(250)
        return com.devalfie.tradingai.explain.DemoExplanations.find(tradeId ?: orderId ?: return null)
    }

    override suspend fun activity(afterId: Long?, limit: Int): List<ActivityEntry> =
        activity.filter { afterId == null || it.id > afterId }.take(limit)

    /** A young record, so the demo shows the "too early" answer with a line to draw. */
    private fun demoForward(today: LocalDate, now: Instant): ForwardDto {
        val days = 25
        val points = (0..days).map { i ->
            val wave = kotlin.math.sin(i / 3.0)
            ForwardPointDto(today.minusDays((days - i).toLong()).toString(), 0.00008 * i + 0.002 * wave, 0.00011 * i, 0.0005 * i + 0.012 * wave, 0.00018 * i + 0.002 * wave)
        }
        val last = points.last()
        fun row(key: String, label: String, other: Double) =
            ForwardComparisonDto(key, label, last.engine, other, state = "too_early", sentence = "Too early to say.")
        return ForwardDto(
            status = "too_early",
            headline = "Too early to tell",
            detail = "$days of the 40 market days needed before any judgement. Calling it ahead or behind takes about a year (252 days).",
            days = days, trades = 6, first = points.first().day, last = last.day,
            comparisons = listOf(
                row("cash", "Cash at Bank Rate", last.cash),
                row("fund", "S&P 500 fund", last.fund),
                row("mix", "12% fund, rest cash (same risk)", last.mix),
            ),
            points = points,
            asOf = now.toString(),
        )
    }

    private fun demoAccounts(now: Instant) = com.devalfie.tradingai.accounts.AccountsDto(
        defaultBook = "paper:demo",
        books = listOf(
            com.devalfie.tradingai.accounts.BookDto("paper:demo", "Paper (demo)", "paper", "paper", "USD", 104_870.15, 61_250.40, 122_500.80, 358.50, 4, now.toString(), running = true, isDefault = true),
            com.devalfie.tradingai.accounts.BookDto("alpaca:demo-live", "Alpaca live (demo)", "alpaca", "live", "USD", 5_120.00, 4_380.25, 4_380.25, 21.40, 1, now.toString(), running = true),
        ),
        consolidated = listOf(
            com.devalfie.tradingai.accounts.ConsolidatedDto("USD", 109_990.15, 65_630.65, 379.90, 5, listOf("paper:demo", "alpaca:demo-live"), emptyList(), now.toString()),
        ),
        asOf = now.toString(),
    )

    override suspend fun accounts(): com.devalfie.tradingai.accounts.AccountsDto = demoAccounts(clock())

    override suspend fun equity(range: String, book: String?): EquityCurve {
        val now = clock().truncatedTo(ChronoUnit.HOURS)
        val (count, step) = when (range) {
            "1d" -> 24 to ChronoUnit.HOURS.duration
            "1w" -> 42 to ChronoUnit.HOURS.duration.multipliedBy(4)
            "1m" -> 30 to ChronoUnit.DAYS.duration
            "3m" -> 90 to ChronoUnit.DAYS.duration
            "1y" -> 52 to ChronoUnit.WEEKS.duration
            else -> 80 to ChronoUnit.WEEKS.duration
        }
        val end = 104_870.15
        val points = (0 until count).map { i ->
            val x = i.toDouble() / (count - 1)
            val wobble = sin(x * 6 * PI) * 900 + sin(x * 17 * PI) * 300
            val equity = end - (1 - x) * 4_870.15 + wobble * (1 - x * 0.6)
            val at = now.minus(step.multipliedBy((count - 1 - i).toLong()))
            EquityPoint(at.toString(), if (i == count - 1) end else equity, 61_250.40)
        }
        return EquityCurve(range, points, now.toString())
    }

    override suspend fun snapshot(equityRange: String, book: String?): Snapshot =
        snapshotFor(equityRange).let { snap ->
            // Demo: other books reuse the same history; only the headline figures change.
            val accounts = demoAccounts(clock())
            snap.copy(
                book = book, accounts = accounts,
                execution = ExecutionSummary(30, 212, 64, 1_284_300.0, 2.4, 1.1, 3.8, 0.71, 308.20, 41.75),
                account = com.devalfie.tradingai.accounts.AccountRules.overlay(
                    snap.account, accounts, book, snap.dailyPnl, LocalDate.ofInstant(clock(), ZoneOffset.UTC).toString(),
                ),
            )
        }

    private suspend fun snapshotFor(equityRange: String): Snapshot {
        delay(400)
        val now = clock()
        val today = LocalDate.ofInstant(now, ZoneOffset.UTC)
        val daily = (0 until 30).map { d ->
            val pnl = listOf(450.0, -312.6, 128.4, 0.0, 610.2, -95.5, 233.0)[d % 7] * (1 + d % 3 * 0.1)
            DailyPnl(today.minusDays(d.toLong()).toString(), 101_200.0, 101_200.0 + pnl, 0.0, pnl, pnl / 101_200.0, pnl * 0.7, d % 4, interest = 2.1)
        }
        return Snapshot(
            forward = demoForward(today, now),
            notices = NoticesDto(
                realMoney = RealMoneyDto(true, listOf("Only 25 of the 252 trading days needed (about a year).")),
            ),
            account = AccountSummary(
                accountId = "demo", cash = 61_250.40, equity = 104_870.15, buyingPower = 122_500.80,
                totalPnl = 4_870.15, dailyPnl = -312.60, weeklyPnl = 1_045.20, unrealisedPnl = 358.50,
                currentDrawdown = 0.021, maxDrawdown = 0.048, mode = "paper", asOf = now.toString(),
                gbp = Pounds(1.25, today.minusDays(1).toString(), 83_896.12, 49_000.32, 3_896.12),
            ),
            positions = if (killed) emptyList() else listOf(
                PositionDto("AAPL", "buy", 50.0, 228.10, 236.45, 11_822.50, 417.50, 0.0366, 219.0, 251.0, "2026-12-11T14:31:00Z"),
                PositionDto("MSFT", "buy", 30.0, 452.00, 447.20, 13_416.00, -144.00, -0.0106, 438.0, 480.0, "2026-12-15T15:02:00Z"),
                PositionDto("SPY", "sell", 25.0, 611.30, 607.90, 15_197.50, 85.00, 0.0056, 622.0, 590.0, "2026-12-18T19:45:00Z"),
                PositionDto("IEF", "buy", 40.0, 95.10, 95.62, 3_824.80, 20.80, 0.0055, 87.0, null, "2026-12-01T14:31:00Z", sleeve = true),
            ),
            trades = listOf(
                TradeDto("t-1004", "NVDA", "buy", 40.0, 141.20, 148.75, "2026-12-16T14:35:00Z", "2026-12-18T16:10:00Z", 298.40, 0.0528, "ensemble", "tai-demo-nvda"),
                TradeDto("t-1003", "TSLA", "sell", 15.0, 402.10, 409.80, "2026-12-12T15:00:00Z", "2026-12-13T18:22:00Z", -119.30, -0.0198, "ensemble", "tai-demo-tsla"),
                TradeDto("t-1002", "AMZN", "buy", 60.0, 214.00, 219.35, "2026-12-08T14:40:00Z", "2026-12-11T20:55:00Z", 316.20, 0.0246, "ensemble"),
            ),
            status = status,
            risk = RiskStatus(
                limits = mapOf(
                    "max_order_value" to JsonPrimitive(25_000),
                    "max_orders_per_minute" to JsonPrimitive(10),
                    "max_orders_per_day" to JsonPrimitive(200),
                    "max_daily_loss_pct" to JsonPrimitive(0.03),
                    "max_drawdown_pct" to JsonPrimitive(0.15),
                ),
                ordersLastMinute = 0, ordersToday = 7, grossExposure = 40_436.0,
                circuitBreaker = CircuitBreaker(dailyLossPct = 0.003, drawdownPct = 0.021, dayStartEquity = 105_182.75, peakEquity = 107_120.0),
                recentRejections = listOf(Rejection(now.minus(60, ChronoUnit.MINUTES).toString(), "TSLA", "buy", 300.0, "max_order_value", "order value 120,000.00 exceeds 25,000.00")),
                asOf = now.toString(),
            ),
            equity = equity(equityRange),
            dailyPnl = daily,
            performance = Performance(
                range = "all", startEquity = 100_000.0, endEquity = 104_870.15, netDeposits = 5_000.0, totalPnl = -129.85,
                totalReturn = -0.0013, realisedPnl = 495.30, trades = 23, winRate = 0.57, avgWin = 210.0, avgLoss = 140.0,
                profitFactor = 1.9, expectancy = 61.0, bestTrade = 620.0, worstTrade = -330.0, maxDrawdown = 0.048,
                sharpe = 1.4, sortino = 2.1, days = 19, interest = 63.0,
                exposure = listOf(Exposure("SPY", 15_197.5, 0.145), Exposure("MSFT", 13_416.0, 0.128), Exposure("AAPL", 11_822.5, 0.113)),
                asOf = now.toString(),
            ),
            funding = FundingSummary(
                currency = "USD", provider = "simulated", transfersEnabled = true,
                availableToWithdraw = availableCents / 100.0, netDeposited = 5_000.0,
                limits = mapOf(
                    "max_deposit" to JsonPrimitive(10_000.0), "max_withdrawal" to JsonPrimitive(1_000.0),
                    "max_daily_withdrawal" to JsonPrimitive(2_500.0), "cooling_off_hours" to JsonPrimitive(48.0),
                ),
                accounts = listOf(
                    BankAccount("ba_demo_main", "Main current account", "4821", now.minus(30, ChronoUnit.DAYS).toString()),
                    BankAccount("ba_demo_new", "New savings", "0937", now.plus(2, ChronoUnit.DAYS).toString()),
                ),
                asOf = now.toString(),
            ),
            transfers = transfers.toList(),
            fetchedAt = now.toString(),
        )
    }
}
