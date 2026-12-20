# Deposits and withdrawals

Moving money is the riskiest thing this system does, so it is deliberately
conservative. Code: `src/trading_ai/funding/`.

## Rules

| Rule | Why |
|---|---|
| Separate `TRADING_API_FUNDING_TOKEN`; unset = no transfers from the phone | A leaked read or control token can never move money |
| Bank accounts can only be added on the server (`trading-ai funding add-account`) | A stolen phone can only send money to accounts you already saved |
| Only a label and the last 4 digits are stored | No account numbers in the database or repo |
| 48 h cooling-off before a new account can receive withdrawals | Time to notice an account you didn't add |
| Two steps: request → confirm with a one-time challenge **and the amount typed again** within 5 min | No single call or replayed request can move money |
| 5 wrong confirmations cancel the transfer | Stops guessing |
| Per-transfer caps (1,000 out / 10,000 in), 2,500 per day out, max 3 pending | Limits the damage of any mistake |
| Withdrawals can't exceed cash | Never forces positions to be sold |
| Integer cents everywhere, double-entry ledger, every posting sums to zero | Balances always reconcile |
| Append-only audit log of every request, refusal, confirmation and settlement | `trading-ai funding audit` |

The phone app adds biometric unlock before every transfer.

Deposits and withdrawals shift the engine's P&L baselines, so a deposit isn't
reported as profit and a withdrawal can't trip the circuit breaker.

## Providers

* **Paper (`--paper-book NAME`)**: simulated. Transfers settle at once and change
  the paper account's cash. Use this to try the whole flow safely.
* **Alpaca (real account)**: manual. Alpaca only offers transfers by API to partner
  firms (Broker API), so a normal account can't move money by API. You request and
  confirm in the app; the app links you to Alpaca's site to do the transfer there;
  then mark it done on the server:

```bash
trading-ai funding transfers                 # find the id
trading-ai funding settle tr_...             # it arrived
trading-ai funding fail tr_... --reason "…"  # it didn't happen
```

## Setup

```bash
trading-ai funding add-account --label "Main bank" --last4 1234
trading-ai mobile-token        # run again and save the value as TRADING_API_FUNDING_TOKEN
```

Optional limits in `.env` (currency units):

```
TRADING_FUNDING_MAX_DEPOSIT=10000
TRADING_FUNDING_MAX_WITHDRAWAL=1000
TRADING_FUNDING_MAX_DAILY_WITHDRAWAL=2500
TRADING_FUNDING_COOLING_OFF_HOURS=48
TRADING_FUNDING_MAX_PENDING=3
```
