"""Score the forward record: return, worst fall and Sharpe, each with an interval."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta

import numpy as np
import pandas as pd
from sqlalchemy.engine import Engine

from trading_ai.portfolio.cash_sweep import MAX_DAILY_MOVE, SweepConfig
from trading_ai.research.forward.arms import (
    PICKERS,
    WIDE,
    WIDE_CALM,
    WIDE_MIN_BUYS,
    WIDE_MIN_DAYS,
)
from trading_ai.research.forward.book import Book, DayRecord, replay
from trading_ai.research.forward.controls import index_and_cash, random_pickers, worst_fall
from trading_ai.research.forward.recorder import load_records
from trading_ai.runtime.calendar import MarketCalendar
from trading_ai.storage.chain import ChainReport, verify_audit_log

YEAR = 252
MIN_DAYS = 40            # fewer daily returns than this: no intervals, no Sharpe
BLOCK = 10               # bootstrap block, keeps volatility clustering
N_BOOT = 2000
BENCHMARKS = ("tbill", "spy", "sixty_forty", "trend_200")
ENGINE = "champion"

Interval = tuple[float, float]


@dataclass
class ArmScore:
    name: str
    days: int
    total_return: float
    max_drawdown: float                       # negative number
    trades: int
    configs: int                              # configurations the record mixes
    invested: float = 0.0                     # average share of equity held
    return_ci: Interval | None = None         # annualised
    drawdown_ci: Interval | None = None       # over a period of this length
    sharpe: float | None = None               # excess over T-bills
    sharpe_ci: Interval | None = None
    versus: dict[str, tuple[float, Interval]] = field(default_factory=dict)  # annual gap


@dataclass
class Yardstick:
    """The engine against one dull alternative over the same dates."""

    label: str
    days: int
    engine: float                             # total return
    other: float
    gap_ci: Interval | None = None            # annualised engine minus other
    years: float | None = None                # of record needed to tell them apart
    beat: tuple[int, int] | None = None       # random pickers beaten, of how many


@dataclass(frozen=True)
class IdleCash:
    """What the engine's idle cash would have earned, kept apart from its trading."""

    days: int
    idle: float                               # average share of the account swept
    trading: float                            # total return of the engine alone
    together: float                           # the same with interest added
    tbills: float                             # all the money in the T-bill fund

    @property
    def interest(self) -> float:
        return self.together - self.trading


@dataclass
class Report:
    chain: ChainReport
    scores: list[ArmScore]
    first: str = ""
    last: str = ""
    missed: int = 0                           # sessions with no record
    late: int = 0
    sources: tuple[str, ...] = ()
    yardsticks: list[Yardstick] = field(default_factory=list)
    engine_trades: int = 0
    engine_days: int = 0
    pounds: list[Yardstick] = field(default_factory=list)
    trials: list[str] = field(default_factory=list)     # one line per list on trial
    idle: IdleCash | None = None


def _quantiles(values: np.ndarray) -> Interval:
    lo, hi = np.quantile(values, [0.025, 0.975])
    return float(lo), float(hi)


def _samples(n: int, seed: int = 7) -> np.ndarray:
    """Moving-block bootstrap indices, shape (N_BOOT, n). Shared by all arms so
    that differences between arms are paired."""
    block = min(BLOCK, n // 4)
    rng = np.random.default_rng(seed)
    starts = rng.integers(0, n - block + 1, size=(N_BOOT, math.ceil(n / block)))
    idx: np.ndarray = (starts[:, :, None] + np.arange(block)).reshape(N_BOOT, -1)[:, :n]
    return idx


def _drawdown(returns: np.ndarray) -> np.ndarray:
    equity = np.cumprod(1 + returns, axis=-1)
    equity = np.concatenate([np.ones((*equity.shape[:-1], 1)), equity], axis=-1)
    worst: np.ndarray = (equity / np.maximum.accumulate(equity, axis=-1) - 1).min(axis=-1)
    return worst


def _sharpe(excess: np.ndarray) -> np.ndarray:
    sd = excess.std(axis=-1, ddof=1)
    out: np.ndarray = np.where(sd > 1e-12, excess.mean(axis=-1) / np.where(sd > 1e-12, sd, 1), 0.0)
    return out * math.sqrt(YEAR)


def score(book: Book, names: Sequence[str] | None = None) -> list[ArmScore]:
    curves = {n: pd.Series(dict(a.curve)) for n, a in book.accounts.items()}
    returns = {n: c.pct_change().dropna() for n, c in curves.items()}
    out = []
    for name in names or list(book.accounts):
        acct, curve, r = book.accounts[name], curves[name], returns[name]
        s = ArmScore(name, len(r), float(curve.iloc[-1] - 1),
                     float(_drawdown(r.to_numpy())) if len(r) else 0.0,
                     acct.trades, len(acct.configs),
                     float(np.mean(acct.invested)) if acct.invested else 0.0)
        if len(r) >= MIN_DAYS:
            idx = _samples(len(r))
            boot = r.to_numpy()[idx]
            s.return_ci = _quantiles(boot.mean(axis=1) * YEAR)
            s.drawdown_ci = _quantiles(_drawdown(boot))
            cash = returns.get("tbill")
            if name != "tbill" and cash is not None:
                excess = (r - cash.reindex(r.index).fillna(0.0)).to_numpy()
                s.sharpe = float(_sharpe(excess))
                s.sharpe_ci = _quantiles(_sharpe(excess[idx]))
            for other in BENCHMARKS:
                if other != name and other in returns:
                    gap = (r - returns[other].reindex(r.index)).to_numpy()
                    if not np.isnan(gap).any():
                        s.versus[other] = (float(gap.mean() * YEAR),
                                           _quantiles(gap[idx].mean(axis=1) * YEAR))
        out.append(s)
    return out


def against(label: str, mine: pd.Series, other: pd.Series) -> Yardstick:
    other = other.reindex(mine.index).fillna(0.0)
    y = Yardstick(label, len(mine), float((1 + mine).prod() - 1),
                  float((1 + other).prod() - 1))
    if len(mine) >= MIN_DAYS:
        gap = (mine - other).to_numpy()
        y.gap_ci = _quantiles(gap[_samples(len(gap))].mean(axis=1) * YEAR)
        mean = abs(gap.mean() * YEAR)
        if mean > 1e-6:
            y.years = float((1.96 * gap.std(ddof=1) * math.sqrt(YEAR) / mean) ** 2)
    return y


def yardsticks(records: Sequence[DayRecord], book: Book,
               calendar: MarketCalendar) -> list[Yardstick]:
    """The champion against the things anyone could do instead. Idle cash earns
    interest on both sides, except against the random pickers: they hold as much
    cash as the engine does, so neither side is paid for it."""
    if ENGINE not in book.accounts:
        return []
    returns = {n: pd.Series(dict(a.curve)).pct_change().dropna()
               for n, a in book.accounts.items()}
    trading = returns[ENGINE]
    if trading.empty:
        return []
    mine = with_interest(book)
    out = []
    cash = returns.get("tbill")
    if cash is not None and "spy" in returns:
        index = returns["spy"].reindex(mine.index).fillna(0.0)
        weight, mix = index_and_cash(index, cash, worst_fall(mine.to_numpy()))
        out.append(against(f"an index fund plus cash with the same worst drop "
                            f"({weight:.0%} in the index)", mine, mix))
    if "trend_200" in returns:
        out.append(against("holding the index only above its 200-day average",
                            mine, returns["trend_200"]))
    pickers = random_pickers(records, calendar, ENGINE, PICKERS)
    curves = pd.DataFrame({n: pd.Series(dict(a.curve)) for n, a in pickers.accounts.items()})
    if not curves.empty and book.accounts[ENGINE].trades:
        drawn = curves.pct_change().iloc[1:].reindex(mine.index).fillna(0.0)
        y = against("random picks (same days and sizes, other large stocks)",
                     trading, drawn.median(axis=1))
        totals = (1 + drawn).prod() - 1
        y.beat = (int((totals < y.engine - 1e-12).sum()), len(totals))
        y.gap_ci = None                       # the count of pickers beaten is the test
        out.append(y)
    if cash is not None:
        out.append(against("leaving the money in T-bills", mine, cash))
    return out


def _interest(book: Book, sweep: SweepConfig) -> tuple[pd.Series, pd.Series] | None:
    """
    By day: what the T-bill fund would have added to the champion's return on its
    idle cash, and the share of the account that earned it. On the terms of the
    paper account's sweep: part kept back, a cost on every change, nothing for
    cash spent that day, and a fund move too big to be real pays nothing.
    """
    champion, fund = book.accounts.get(ENGINE), book.accounts.get("tbill")
    if champion is None or fund is None or len(champion.curve) < 2:
        return None
    days = [d for d, _ in champion.curve]
    bills = pd.Series(dict(fund.curve)).pct_change().reindex(days[1:]).fillna(0.0)
    bills = bills.where(bills.abs() <= MAX_DAILY_MOVE, 0.0)
    # The curve may have been cut to its newest days; ``invested`` never is.
    invested = np.array([0.0, *champion.invested])[-len(days):]
    free = np.maximum(1 - invested - sweep.reserve_pct, 0.0)      # at each close
    earning = pd.Series(np.minimum(free[:-1], free[1:]), index=bills.index)
    # The fund's own first purchase is already charged in its first return.
    costs = np.abs(np.diff(free)) * sweep.cost_bps / 10_000
    return earning * bills - costs, earning


def with_interest(book: Book) -> pd.Series:
    """
    The champion's daily returns with its idle cash earning the T-bill fund's
    return. For comparing with something whose own cash earns interest: paying one
    side and not the other would measure the interest, not the trading. Without a
    T-bill account in the book nothing is added.
    """
    mine = pd.Series(dict(book.accounts[ENGINE].curve)).pct_change().dropna()
    found = _interest(book, SweepConfig())
    return mine if found is None else mine + found[0]


def idle_cash(book: Book, sweep: SweepConfig | None = None) -> IdleCash | None:
    """The champion's trading and the interest on its idle cash, side by side.
    Worked out from the record; nothing is stored."""
    found = _interest(book, sweep or SweepConfig())
    if found is None:
        return None
    interest, earning = found
    mine = pd.Series(dict(book.accounts[ENGINE].curve)).pct_change().dropna()
    bills = pd.Series(dict(book.accounts["tbill"].curve)).pct_change()
    return IdleCash(len(mine), float(earning.mean()), float((1 + mine).prod() - 1),
                    float((1 + mine + interest).prod() - 1),
                    float((1 + bills.reindex(mine.index).fillna(0.0)).prod() - 1))


def idle_lines(i: IdleCash) -> list[str]:
    return ["## With interest on idle cash", "",
            "Interest is not trading profit. The comparisons above count it, because the cash "
            "they compare with earns interest too. The scores under Details leave it out.", "",
            f"- Trading alone: {_pct(i.trading)}",
            f"- Interest on idle cash: {_pct(i.interest)} ({i.idle:.0%} of the account on "
            "average, at the T-bill fund's return after costs)",
            f"- Together: {_pct(i.together)}, over {i.days} trading days. All of it in T-bills: "
            f"{_pct(i.tbills)}", "",
            "The built-in paper account pays this. Alpaca's paper account does not, and it is "
            "not confirmed that a UK customer can get it at Alpaca. If the real account does not "
            "pay it, the comparisons above flatter the engine.", ""]


@dataclass(frozen=True)
class PoundSeries:
    """Daily returns in pounds over the same dates, one row per recorded day."""

    start: date                    # the day the first return is measured from
    engine: pd.Series
    fund: pd.Series                # the index alone, in pounds
    cash: pd.Series                # Bank Rate
    mix: pd.Series                 # fund plus cash with the engine's worst fall
    fund_weight: float             # share of the mix held in the fund


def pound_series(records: Sequence[DayRecord], book: Book,
                 since: date | None = None) -> PoundSeries | None:
    """
    The champion as a UK saver sees it: its dollar equity turned into pounds,
    beside cash at Bank Rate and the index (also in pounds). Its idle dollars earn
    the T-bill fund's return, as the other side's cash earns Bank Rate. ``since`` starts the
    comparison at that day's close. None until two days carry a pound rate.
    """
    rates = {r.asof: r.gbpusd for r in records if r.gbpusd}
    if ENGINE not in book.accounts or "spy" not in book.accounts or len(rates) < 2:
        return None
    if len(book.accounts[ENGINE].curve) < 2:
        return None
    first = book.accounts[ENGINE].curve[0][0]
    mine = pd.concat([pd.Series({first: 1.0}), (1 + with_interest(book)).cumprod()])
    index = pd.Series(dict(book.accounts["spy"].curve)).reindex(mine.index).ffill()
    fx = pd.Series(rates).reindex(mine.index.union(pd.Index(rates))).sort_index().ffill()
    fx = fx.reindex(mine.index).dropna()
    if since is not None:
        fx = fx[fx.index >= since]
    if len(fx) < 2:
        return None
    mine_gbp = (mine.reindex(fx.index) / fx).pct_change().dropna()
    index_gbp = (index.reindex(fx.index) / fx).pct_change().dropna()
    bank = pd.Series({r.asof: r.uk_rate for r in records if r.uk_rate is not None})
    bank = bank.reindex(fx.index.union(bank.index)).sort_index().ffill().bfill()
    days = list(fx.index)
    cash = pd.Series({day: float(bank.get(before, 0.0)) * (day - before).days / 365
                      for before, day in zip(days, days[1:], strict=False)})
    weight, mix = index_and_cash(index_gbp, cash, worst_fall(mine_gbp.to_numpy()))
    return PoundSeries(days[0], mine_gbp, index_gbp, cash, mix, weight)


def pound_yardsticks(records: Sequence[DayRecord], book: Book) -> list[Yardstick]:
    """The champion in pounds against cash at Bank Rate, then against the index
    mixed with that cash to the same worst fall."""
    s = pound_series(records, book)
    if s is None:
        return []
    return [against("cash in a UK account at Bank Rate", s.engine, s.cash),
            against(f"an S&P 500 fund in pounds plus that cash, with the same worst drop "
                    f"({s.fund_weight:.0%} in the fund)", s.engine, s.mix)]


def dollar_yardstick(book: Book) -> Yardstick | None:
    """The champion against all the money in T-bills, in dollars. Cash earns the
    same on both sides and no exchange rate enters, so the gap is the trading. A fall
    too big to be real is left out: it would make T-bills easier to beat."""
    if ENGINE not in book.accounts or "tbill" not in book.accounts:
        return None
    bills = pd.Series(dict(book.accounts["tbill"].curve)).pct_change().dropna()
    bills = bills.where(bills >= -MAX_DAILY_MOVE, 0.0)
    return against("US T-bills in dollars", with_interest(book), bills)


def how_sure(y: Yardstick) -> str:
    if y.days < MIN_DAYS:
        return f"Too early to say: {y.days} trading days, at least {MIN_DAYS} needed."
    if y.beat is not None:
        beaten, total = y.beat
        said = f"It beat {beaten} of {total} random pickers. "
        if beaten >= 0.975 * total:
            return said + ("That is unlikely to be luck." if y.days >= YEAR else
                           "Promising, but under a year of record.")
        if beaten <= 0.025 * total:
            return said + "Its picks are doing worse than chance."
        return said + "That is within what luck would do."
    lo, hi = y.gap_ci or (0.0, 0.0)
    if lo > 0 or hi < 0:
        side = "ahead" if lo > 0 else "behind"
        if y.days >= YEAR:
            return f"It is {side} by more than luck would explain."
        return f"It is {side} beyond the daily noise, but under a year of record."
    need = f" At this gap, telling them apart takes about {y.years:.0f} years." \
        if y.years is not None and y.years >= 1.5 else ""
    return f"Too close to call: luck could explain the gap either way.{need}"


def _compare(y: Yardstick) -> str:
    side = "level with" if abs(y.engine - y.other) < 5e-5 else \
        "ahead of" if y.engine > y.other else "behind"
    return (f"- **{side.capitalize()}** {y.label}: engine {_pct(y.engine)}, "
            f"other {_pct(y.other)}. {how_sure(y)}")


def plain_answer(rep: Report) -> list[str]:
    if not rep.yardsticks:
        return ["Too early to say. The record needs at least two trading days."]
    lines = [f"{rep.engine_days} trading days, {rep.engine_trades} trades so far."]
    if not rep.engine_trades:
        lines.append("The engine has not traded yet, so there is nothing to judge.")
    return [*lines, *[_compare(y) for y in rep.yardsticks]]


def years_needed(sharpe: float) -> float:
    """Years of daily data to show a Sharpe above zero at 95% one-sided confidence."""
    return (1.645 / sharpe) ** 2 * (1 + sharpe ** 2 / 2)


def verdict(s: ArmScore) -> str:
    if s.sharpe is None or s.sharpe_ci is None:
        return f"{s.name}: too few days ({s.days}) to say anything."
    beaten = [b for b in BENCHMARKS if b in s.versus and s.versus[b][1][0] > 0]
    if s.sharpe_ci[0] > 0 and s.days >= YEAR and len(beaten) == len(s.versus) and beaten:
        return f"{s.name}: ahead of T-bills, SPY and 60/40 beyond the noise."
    need = f" At this Sharpe, proof takes about {years_needed(s.sharpe):.1f} years." \
        if s.sharpe > 0.05 else ""
    return f"{s.name}: does not show skill yet.{need}"


def missed_sessions(days: Sequence[date], calendar: MarketCalendar) -> int:
    """Market days between the first and last of ``days`` that are not among them."""
    if not days:
        return 0
    missed, day = 0, days[0]
    have = set(days)
    while day < days[-1]:
        day += timedelta(days=1)
        if day not in have and calendar.session_at(datetime.combine(day, time(17), tzinfo=UTC)) is not None:
            missed += 1
    return missed


def trial_lines(records: Sequence[DayRecord], book: Book) -> list[str]:
    """Each list on trial beside the champion over the same days."""
    champion = dict(book.accounts[ENGINE].curve) if ENGINE in book.accounts else {}
    latest: dict[str, tuple[DayRecord, int]] = {}
    for rec in records:
        for name in rec.trials:
            latest[name] = (rec, latest[name][1] + 1 if name in latest else 1)
    lines = []
    for name, (rec, count) in latest.items():
        entry = rec.trials[name]
        since = date.fromisoformat(entry["since"])
        line = (f"- `{name}` ({', '.join(entry['symbols'])}): {_pct(entry['total'])} from "
                f"{since} to {rec.asof}, {count} days recorded")
        if since in champion and rec.asof in champion:
            line += f". Champion over the same dates: {_pct(champion[rec.asof] / champion[since] - 1)}"
        lines.append(line + ".")
    return lines + _pair_lines(records)


def _pair_lines(records: Sequence[DayRecord]) -> list[str]:
    """How far the VIX pair is from having enough data to be judged."""
    paired = [r.trials for r in records if WIDE in r.trials and WIDE_CALM in r.trials]
    if not paired:
        return []
    days = len(paired) - 1                     # the first day only starts the pair
    buys = sum(o["side"] == "buy" and o["status"] != "rejected"
               for t in paired for o in t[WIDE]["sent"])
    calm = sum(t[WIDE_CALM]["calm"] for t in paired)
    enough = days >= WIDE_MIN_DAYS and buys >= WIDE_MIN_BUYS
    state = "Enough to judge" if enough else "Too early to judge"
    return [f"- {state} `{WIDE_CALM}` against `{WIDE}`: {days} of {WIDE_MIN_DAYS} paired days, "
            f"{buys} of {WIDE_MIN_BUYS} buys by `{WIDE}`; the VIX rule allowed buying on "
            f"{calm} of {len(paired)} days."]


def build(engine: Engine, calendar: MarketCalendar | None = None) -> Report:
    calendar = calendar or MarketCalendar()
    chain = verify_audit_log(engine)
    records = load_records(engine)
    book = replay(records, calendar)
    if not book.days:
        return Report(chain, [])
    champion = book.accounts.get(ENGINE)
    return Report(chain, score(book), book.days[0].isoformat(), book.days[-1].isoformat(),
                  missed_sessions(book.days, calendar), len(book.late), tuple(sorted(book.sources)),
                  yardsticks(records, book, calendar),
                  champion.trades if champion else 0,
                  len(champion.curve) - 1 if champion else 0,
                  pound_yardsticks(records, book), trial_lines(records, book),
                  idle_cash(book))


def _pct(x: float) -> str:
    return f"{x:+.2%}"


def _ci(ci: Interval | None, fmt: str = "pct") -> str:
    if ci is None:
        return "-"
    return f"{_pct(ci[0])} to {_pct(ci[1])}" if fmt == "pct" else f"{ci[0]:.2f} to {ci[1]:.2f}"


def markdown(rep: Report) -> str:
    lines = ["# Forward paper record", ""]
    if not rep.chain.ok:
        lines += [f"**AUDIT CHAIN BROKEN: {rep.chain.summary()}** Do not trust these numbers.", ""]
    if not rep.scores:
        return "\n".join([*lines, "Nothing recorded yet."])
    lines += ["## Is the engine ahead?", "", *plain_answer(rep), ""]
    if rep.pounds:
        lines += ["## In pounds", "",
                  "The account is in dollars, so these include the exchange rate.", "",
                  *[_compare(y) for y in rep.pounds], ""]
    if rep.idle:
        lines += idle_lines(rep.idle)
    if rep.trials:
        lines += ["## Lists on trial", "",
                  "Followed by the same engine, for the record only: never traded, not scored "
                  "below and no part of the real-money proof. Dollar returns.", "",
                  *rep.trials, ""]
    lines += ["## Details", ""]
    lines += [f"{rep.first} to {rep.last}. Sessions with no record: {rep.missed}. "
              f"Records written too late (orders ignored): {rep.late}. "
              f"Prices: {', '.join(rep.sources)}.",
              f"Audit head: `{rep.chain.head}`", "",
              "Intervals are 95%. Sharpe is measured over T-bills.", "",
              "| Arm | Days | Return | Yearly return (95%) | Worst fall | Worst fall (95%) "
              "| Sharpe | Sharpe (95%) | Trades | Invested |",
              "|---|---|---|---|---|---|---|---|---|---|"]
    for s in rep.scores:
        lines.append(
            f"| {s.name} | {s.days} | {_pct(s.total_return)} | {_ci(s.return_ci)} "
            f"| {_pct(s.max_drawdown)} | {_ci(s.drawdown_ci)} "
            f"| {'-' if s.sharpe is None else format(s.sharpe, '.2f')} "
            f"| {_ci(s.sharpe_ci, 'num')} | {s.trades} | {s.invested:.0%} |")
    engines = [s for s in rep.scores if s.name not in BENCHMARKS]
    gaps = [f"- {s.name} minus {b}: {_pct(mean)} a year ({_ci(ci)})"
            for s in engines for b, (mean, ci) in s.versus.items()]
    if gaps:
        lines += ["", "## Against the benchmarks", "", *gaps]
    lines += ["", "## What this shows", "", *[f"- {verdict(s)}" for s in engines]]
    if any(s.name == "scan" for s in engines):
        lines.append("- `scan` is the champion limited to the market-scan shortlist. It is a "
                     "log only and never traded.")
    mixed = [f"{s.name} ({s.configs})" for s in engines if s.configs > 1]
    if mixed:
        lines.append(f"- The record mixes several configurations: {', '.join(mixed)}.")
    lines.append("- Fills are modelled (next open plus costs). Idle cash in engine arms earns "
                 "nothing in the table and gaps under Details.")
    return "\n".join(lines)
