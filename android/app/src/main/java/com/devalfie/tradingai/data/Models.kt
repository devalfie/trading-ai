package com.devalfie.tradingai.data

import kotlinx.serialization.SerialName
import kotlinx.serialization.Serializable
import kotlinx.serialization.json.JsonElement

/*
 * Wire format of the mobile API, as described in docs/mobile-api.md (v1.1 + Funding).
 * Field names follow the server's pydantic schemas in src/trading_ai/api/schemas.py.
 * Unknown fields are ignored, and fields the server may omit or send as null have defaults,
 * so a newer server never breaks an older app.
 */

@Serializable
data class AccountSummary(
    @SerialName("account_id") val accountId: String,
    val currency: String = "USD",
    val cash: Double,
    val equity: Double,
    @SerialName("buying_power") val buyingPower: Double,
    @SerialName("total_pnl") val totalPnl: Double = 0.0,
    @SerialName("daily_pnl") val dailyPnl: Double = 0.0,
    @SerialName("weekly_pnl") val weeklyPnl: Double? = null,
    @SerialName("unrealised_pnl") val unrealisedPnl: Double? = null,
    @SerialName("current_drawdown") val currentDrawdown: Double = 0.0,
    @SerialName("max_drawdown") val maxDrawdown: Double? = null,
    val mode: String = "paper", // "paper" or "live"
    @SerialName("as_of") val asOf: String,
    // Absent for a non-dollar account or when the server has no recent exchange rate.
    val gbp: Pounds? = null,
)

/** The headline figures again, roughly, in pounds at one day's rate. */
@Serializable
data class Pounds(
    val rate: Double, // dollars per pound
    @SerialName("rate_date") val rateDate: String,
    val equity: Double,
    val cash: Double,
    @SerialName("total_pnl") val totalPnl: Double,
)

@Serializable
data class PositionDto(
    val symbol: String,
    val side: String, // "buy" (long) or "sell" (short)
    val quantity: Double,
    @SerialName("avg_entry_price") val avgEntryPrice: Double,
    @SerialName("last_price") val lastPrice: Double? = null,
    @SerialName("market_value") val marketValue: Double,
    @SerialName("unrealised_pnl") val unrealisedPnl: Double,
    @SerialName("unrealised_pnl_pct") val unrealisedPnlPct: Double? = null,
    // Since v1.1 these are the levels the engine actually enforces (trailing stops included).
    @SerialName("stop_loss") val stopLoss: Double? = null,
    @SerialName("take_profit") val takeProfit: Double? = null,
    @SerialName("opened_at") val openedAt: String? = null,
    // v1.5: a stop order is resting at the broker. False also means unknown.
    @SerialName("broker_stop") val brokerStop: Boolean = false,
    // Shares whose stop at the broker outlasts today, so it works with the laptop off.
    @SerialName("lasting_stop_quantity") val lastingStopQuantity: Double = 0.0,
    // Held by the monthly fund mix, not bought on a signal.
    val sleeve: Boolean = false,
)

@Serializable
data class TradeDto(
    @SerialName("trade_id") val tradeId: String,
    val symbol: String,
    val side: String,
    val quantity: Double,
    @SerialName("entry_price") val entryPrice: Double,
    @SerialName("exit_price") val exitPrice: Double,
    @SerialName("entry_time") val entryTime: String,
    @SerialName("exit_time") val exitTime: String,
    @SerialName("net_pnl") val netPnl: Double,
    @SerialName("pnl_pct") val pnlPct: Double,
    val strategy: String? = null,
    // v1.3: set when the server saved why this trade was made; shows the "Why?" button.
    @SerialName("explanation_id") val explanationId: String? = null,
)

@Serializable
data class TradesPage(
    val items: List<TradeDto>,
    @SerialName("next_cursor") val nextCursor: String? = null,
)

@Serializable
data class StatusDto(
    val paused: Boolean = false,
    @SerialName("pause_reason") val pauseReason: String? = null,
    @SerialName("paused_at") val pausedAt: String? = null,
    @SerialName("risk_halted") val riskHalted: Boolean = false,
    val mode: String = "paper",
    val symbols: List<String> = emptyList(),
    @SerialName("controls_enabled") val controlsEnabled: Boolean = false,
    @SerialName("reconciliation_ok") val reconciliationOk: Boolean? = null,
    @SerialName("reconciliation_issues") val reconciliationIssues: List<String> = emptyList(),
    @SerialName("as_of") val asOf: String? = null,
    // v1.5: the fixed loss floor below the account's high. Resume never lifts it.
    @SerialName("drawdown_from_high") val drawdownFromHigh: Double? = null,
    @SerialName("drawdown_floor") val drawdownFloor: Double? = null,
    @SerialName("floor_blocked") val floorBlocked: Boolean = false,
)

// ── v1.1 analytics ──────────────────────────────────────────

@Serializable
data class EquityPoint(val t: String, val equity: Double, val cash: Double? = null)

@Serializable
data class EquityCurve(
    val range: String,
    val points: List<EquityPoint> = emptyList(),
    @SerialName("as_of") val asOf: String? = null,
)

@Serializable
data class DailyPnl(
    val date: String,
    @SerialName("start_equity") val startEquity: Double,
    @SerialName("end_equity") val endEquity: Double,
    @SerialName("net_flows") val netFlows: Double = 0.0,
    val pnl: Double,
    @SerialName("pnl_pct") val pnlPct: Double,
    @SerialName("realised_pnl") val realisedPnl: Double = 0.0,
    val trades: Int = 0,
    // Earned on idle cash. Never part of pnl.
    val interest: Double = 0.0,
)

@Serializable
data class Exposure(
    val symbol: String,
    @SerialName("market_value") val marketValue: Double,
    @SerialName("pct_of_equity") val pctOfEquity: Double,
)

@Serializable
data class Performance(
    val range: String = "all",
    @SerialName("start_equity") val startEquity: Double? = null,
    @SerialName("end_equity") val endEquity: Double? = null,
    @SerialName("net_deposits") val netDeposits: Double = 0.0,
    @SerialName("total_pnl") val totalPnl: Double = 0.0,
    @SerialName("total_return") val totalReturn: Double = 0.0,
    @SerialName("realised_pnl") val realisedPnl: Double = 0.0,
    val trades: Int = 0,
    @SerialName("win_rate") val winRate: Double = 0.0,
    @SerialName("avg_win") val avgWin: Double = 0.0,
    @SerialName("avg_loss") val avgLoss: Double = 0.0,
    @SerialName("profit_factor") val profitFactor: Double? = null,
    val expectancy: Double = 0.0,
    @SerialName("best_trade") val bestTrade: Double? = null,
    @SerialName("worst_trade") val worstTrade: Double? = null,
    @SerialName("max_drawdown") val maxDrawdown: Double = 0.0,
    val sharpe: Double? = null,
    val sortino: Double? = null,
    val days: Int = 0,
    val exposure: List<Exposure> = emptyList(),
    // Earned on idle cash. Never part of totalPnl.
    val interest: Double = 0.0,
    @SerialName("sleeve_trades") val sleeveTrades: Int = 0,
    @SerialName("sleeve_realised_pnl") val sleeveRealisedPnl: Double = 0.0,
    @SerialName("as_of") val asOf: String? = null,
)

@Serializable
data class ActivityEntry(
    val id: Long,
    val at: String,
    val kind: String, // signal|order|blocked|pause|resume|kill|breaker|reconciliation|error|…
    val level: String = "info", // info|warning|critical
    val message: String,
    val symbol: String? = null,
    // v1.3: for order entries, the order's client id; GET /orders/{id}/explanation.
    @SerialName("explanation_id") val explanationId: String? = null,
)

@Serializable
data class CircuitBreaker(
    val tripped: Boolean = false,
    val reason: String? = null,
    @SerialName("tripped_at") val trippedAt: String? = null,
    @SerialName("daily_loss_pct") val dailyLossPct: Double = 0.0,
    @SerialName("drawdown_pct") val drawdownPct: Double = 0.0,
    @SerialName("day_start_equity") val dayStartEquity: Double? = null,
    @SerialName("peak_equity") val peakEquity: Double? = null,
)

@Serializable
data class Rejection(
    val at: String,
    val symbol: String,
    val side: String,
    val quantity: Double,
    val check: String,
    val reason: String,
)

@Serializable
data class RiskStatus(
    // Free-form on purpose: the server adds limits over time; the app shows them generically.
    val limits: Map<String, JsonElement> = emptyMap(),
    @SerialName("orders_last_minute") val ordersLastMinute: Int = 0,
    @SerialName("orders_today") val ordersToday: Int = 0,
    @SerialName("gross_exposure") val grossExposure: Double = 0.0,
    @SerialName("circuit_breaker") val circuitBreaker: CircuitBreaker = CircuitBreaker(),
    @SerialName("recent_rejections") val recentRejections: List<Rejection> = emptyList(),
    @SerialName("as_of") val asOf: String? = null,
)

// ── funding ─────────────────────────────────────────────────

@Serializable
data class BankAccount(
    @SerialName("account_id") val accountId: String,
    val label: String,
    val last4: String,
    // New accounts have a cooling-off period before money can be withdrawn to them.
    @SerialName("withdrawals_allowed_from") val withdrawalsAllowedFrom: String? = null,
)

@Serializable
data class FundingSummary(
    val currency: String = "USD",
    val provider: String = "simulated", // simulated|manual
    @SerialName("manual_url") val manualUrl: String? = null,
    @SerialName("transfers_enabled") val transfersEnabled: Boolean = false,
    @SerialName("available_to_withdraw") val availableToWithdraw: Double = 0.0,
    @SerialName("pending_deposits") val pendingDeposits: Double = 0.0,
    @SerialName("pending_withdrawals") val pendingWithdrawals: Double = 0.0,
    @SerialName("net_deposited") val netDeposited: Double = 0.0,
    @SerialName("withdrawn_today") val withdrawnToday: Double = 0.0,
    val limits: Map<String, JsonElement> = emptyMap(),
    val accounts: List<BankAccount> = emptyList(),
    @SerialName("as_of") val asOf: String? = null,
)

@Serializable
data class Transfer(
    @SerialName("transfer_id") val transferId: String,
    val direction: String, // deposit|withdrawal
    val amount: Double,
    val currency: String = "USD",
    @SerialName("bank_account_id") val bankAccountId: String,
    val status: String, // awaiting_confirmation|submitted|settled|failed|cancelled|expired
    @SerialName("created_at") val createdAt: String,
    @SerialName("updated_at") val updatedAt: String? = null,
    @SerialName("confirm_by") val confirmBy: String? = null,
    val provider: String? = null,
    @SerialName("failure_reason") val failureReason: String? = null,
    // v1.2: who settled it. "auto" = matched to the broker's cash activity [matchedActivityId];
    // "manual" = the server operator marked it; null = not settled (yet).
    @SerialName("settled_by") val settledBy: String? = null,
    @SerialName("matched_activity_id") val matchedActivityId: String? = null,
) {
    /** Cash the broker shows that nobody requested in the app (provider/account "external"). */
    val external: Boolean get() = provider == "external" || bankAccountId == "external"
}

@Serializable
data class TransferCreated(val transfer: Transfer, val challenge: String)

@Serializable
internal data class TransferRequestBody(
    val direction: String,
    val amount: String, // decimal string: money never travels as a float
    @SerialName("bank_account_id") val bankAccountId: String,
    @SerialName("idempotency_key") val idempotencyKey: String,
)

@Serializable
internal data class TransferConfirmBody(val challenge: String, val amount: String)

@Serializable
internal data class KillBody(val confirm: String, val reason: String)

@Serializable
internal data class PauseBody(val reason: String)

// ── what the screens show ───────────────────────────────────

/**
 * Everything the dashboard shows, fetched together so the screens agree with each other.
 * Optional parts are null when the server doesn't offer them (404): analytics need the
 * database, funding needs to be set up. Serializable so it can be cached for offline use.
 */
@Serializable
data class Snapshot(
    val account: AccountSummary,
    val positions: List<PositionDto>,
    val trades: List<TradeDto>,
    val status: StatusDto? = null,
    val risk: RiskStatus? = null,
    val equity: EquityCurve? = null,
    val dailyPnl: List<DailyPnl>? = null,
    val performance: Performance? = null,
    val funding: FundingSummary? = null,
    val transfers: List<Transfer> = emptyList(),
    val fetchedAt: String? = null,
    val warnings: List<String> = emptyList(),
    /** The book shown (null = the engine's own), and the account list when the server has one. */
    val book: String? = null,
    val accounts: com.devalfie.tradingai.accounts.AccountsDto? = null,
    /** Execution quality, when the server runs smart execution (404 = hidden). */
    val execution: ExecutionSummary? = null,
    /** The engine against cash and a share fund (404 = hidden). */
    val forward: ForwardDto? = null,
    /** Things worth the owner's attention (null = an older server, or not loaded). */
    val notices: NoticesDto? = null,
) {
    val analyticsAvailable: Boolean get() = equity != null || dailyPnl != null || performance != null
}

/** GET /api/v1/execution/summary (v1.4; only with smart execution on). Slippage vs arrival mid, positive = cost. */
@Serializable
data class ExecutionSummary(
    val days: Int? = null,
    val fills: Int = 0,
    val orders: Int = 0,
    val notional: Double = 0.0,
    @SerialName("avg_slippage_bps") val avgSlippageBps: Double? = null,
    @SerialName("avg_slice_slippage_bps") val avgSliceSlippageBps: Double? = null,
    @SerialName("avg_spread_bps") val avgSpreadBps: Double? = null,
    @SerialName("limit_fill_share") val limitFillShare: Double? = null,
    @SerialName("cost_usd") val costUsd: Double = 0.0,
    val commission: Double = 0.0,
)
