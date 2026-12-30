"""Does a signal beat chance, and does it pay its costs?

Rows are trading days, columns are symbols. Being held on day ``t`` earns the move from the
open of ``t`` to the open of ``t+1``. With several symbols the return is measured against the
equal-weight average of all members that day; with one symbol, against its days not held.

Two averages are always given, because they can disagree:

* ``by_day``      every day counts the same, however few names are held
* ``by_holding``  every name held on a day counts the same

p is the share of random date shifts that do at least as well in the expected direction. Every
holding moves by the same number of days within a half, so streaks and the mix of names stay.
Shifts nearer than ``MIN_SHIFT`` days are not used: they still contain the signal's own move.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

import numpy as np
import pandas as pd

Direction = Literal["plus", "minus"]
Halves = Sequence[tuple[str, str]]

TUNING: Halves = (("2006-03-01", "2008-12-31"), ("2020-02-03", "2022-12-30"))
RESERVED: Halves = (("2009-01-01", "2018-12-31"), ("2023-01-01", "2262-01-01"))
MIN_SHIFT = 30
COST_BPS = 14.0          # a round trip: 5 bps commission and 2 bps slippage each way
_BPS = 1e4
_FOUND = 0.8             # how often an effect of the "detectable" size is found, at the 5% level
_POWER_TRIALS, _POWER_SHUFFLES = 300, 400
_LONG_ENOUGH = 5 * MIN_SHIFT     # days a period needs to leave room for dates away from both


@dataclass(frozen=True)
class Weighted:
    """One way of averaging. Effects are in bps per day held, before costs unless named net."""

    effect: float
    halves: tuple[float, ...]
    extra_lag: float         # the same holdings one day later
    net: float | None        # after costs; None for "minus" ideas, which are not bought
    net_halves: tuple[float, ...] | None
    p: float
    detectable: float        # an effect this size would be found about 80% of the time; inf if none would,
    #                          nan if the period is too short to tell


@dataclass(frozen=True)
class Score:
    direction: Direction
    by_day: Weighted
    by_holding: Weighted
    entries: tuple[int, ...]     # per half
    days_held: tuple[int, ...]   # per half, days with at least one name held
    shuffles: int

    def _signed(self, x: float) -> float:
        return x if self.direction == "plus" else -x

    @property
    def right_sign(self) -> bool:
        """The expected sign in every half, by day and by holding."""
        return all(self._signed(h) > 0 for w in (self.by_day, self.by_holding) for h in w.halves)

    @property
    def survives_lag(self) -> bool:
        """At least half the effect is left one day later, by day and by holding."""
        return all(self._signed(w.effect) > 0
                   and self._signed(w.extra_lag) >= self._signed(w.effect) / 2
                   for w in (self.by_day, self.by_holding))

    @property
    def pays_costs(self) -> bool | None:
        """Above zero after costs in every half, both ways. None for "minus" ideas."""
        nets = (self.by_day.net_halves, self.by_holding.net_halves)
        if nets[0] is None or nets[1] is None:
            return None
        return all(n > 0 for half in nets for n in half or ())

    def register_cells(self) -> str:
        """The last two cells of a register row: p, then the result."""
        d, h = self.by_day, self.by_holding
        per_half = " / ".join(f"{x:+.1f}" for x in d.halves)
        cost = "" if d.net is None else f", {d.net:+.1f} after costs"
        yes = {True: "yes", False: "NO", None: "not bought"}
        return (f"{d.p:.4f} | {d.effect:+.1f} bp a day ({per_half} by half){cost}, extra day of lag "
                f"{d.extra_lag:+.1f}; by holding {h.effect:+.1f} "
                f"({' / '.join(f'{x:+.1f}' for x in h.halves)}), p {h.p:.4f}. "
                f"Right sign throughout: {yes[self.right_sign]}. "
                f"Survives lag: {yes[self.survives_lag]}. Pays costs: {yes[self.pays_costs]} |")


@dataclass(frozen=True)
class Checks:
    """Does the test itself work on these prices and this holding pattern?"""

    planted_bps: float
    planted_p: float          # should be tiny: a real effect is found
    false_alarms: float       # share of random dates with p under 5%: should be about 0.05

    @property
    def ok(self) -> bool:
        return self.planted_p < 0.01 and 0.01 <= self.false_alarms <= 0.10


@dataclass(frozen=True)
class _Half:
    held: np.ndarray      # bool, days x names
    returns: np.ndarray   # 0 where there is no return
    ok: np.ndarray        # bool: a member with a return that day


def hold_after(signals: pd.DataFrame, days: int, lag: int = 1) -> pd.DataFrame:
    """Held from the open ``lag`` days after a signal's close, for ``days`` days."""
    if lag < 1:
        raise ValueError("lag must be at least 1: a signal known at the close is bought at the next open")
    if days < 1:
        raise ValueError("days must be at least 1")
    on = _as_bool(signals, "signals")
    out = np.zeros_like(on)
    for d in range(lag, min(lag + days, len(on))):
        out[d:] |= on[:-d]
    return pd.DataFrame(out, index=signals.index, columns=signals.columns)


def score_signals(signals: pd.DataFrame, opens: pd.DataFrame, direction: Direction, *,
                  hold: int, lag: int = 1, members: pd.DataFrame | None = None,
                  halves: Halves = TUNING, cost_bps: float = COST_BPS, shuffles: int = 5000,
                  seed: int = 0, allow_reserved: bool = False) -> Score:
    """Score signals known at each day's close. A signal from before a half starts is ignored in it."""
    _check_frames(signals, opens, members)
    _check_halves(halves, allow_reserved)
    held = pd.concat([hold_after(signals.loc[a:b], hold, lag) for a, b in halves])
    return score_held(held.reindex(opens.index, fill_value=False), opens, direction,
                      members=members, halves=halves, cost_bps=cost_bps, shuffles=shuffles,
                      seed=seed, allow_reserved=allow_reserved)


def score_held(held: pd.DataFrame, opens: pd.DataFrame, direction: Direction, *,
               members: pd.DataFrame | None = None, halves: Halves = TUNING,
               cost_bps: float = COST_BPS, shuffles: int = 5000, seed: int = 0,
               allow_reserved: bool = False) -> Score:
    """Score holdings given directly, for dates known in advance (True on t: held from t's open).

    Use ``score_signals`` for anything worked out from prices, because it enforces the lag.
    """
    if direction not in ("plus", "minus"):
        raise ValueError("direction must be 'plus' or 'minus'")
    if shuffles < 2000:
        raise ValueError("the register asks for at least 2,000 shuffles")
    parts = _split(held, opens, members, halves, allow_reserved)
    if any(not (h.held & h.ok).any() for h in parts):
        raise ValueError("nothing is held in at least one half")
    sign = 1.0 if direction == "plus" else -1.0
    late = [_Half(_delay(h.held), h.returns, h.ok) for h in parts]
    charged = [_charge(h, cost_bps) for h in parts] if direction == "plus" else None
    if not all(np.isfinite(_effect([h], by_day)) for h in parts for by_day in (True, False)):
        raise ValueError("held on every scored day of a half, so there is nothing to compare with")
    weighted = []
    for by_day in (True, False):
        shifted = [_all_shifts(h, by_day) for h in parts]
        real, null = _real_and_null(shifted, shuffles, seed)
        net = net_halves = None
        if charged is not None:
            net = _effect(charged, by_day, parts)
            net_halves = tuple(_effect([c], by_day, [h]) for c, h in zip(charged, parts))
        smallest = _detectable(shifted, _spread(parts, by_day), sign, seed)
        weighted.append(Weighted(
            effect=real * _BPS, halves=tuple(_effect([h], by_day) for h in parts),
            extra_lag=_effect(late, by_day), net=net, net_halves=net_halves,
            p=_p(real, null, sign, _distinct(parts)), detectable=smallest * _BPS))
    return Score(direction, weighted[0], weighted[1],
                 tuple(int(_entries(h).sum()) for h in parts),
                 tuple(int((h.held & h.ok).any(axis=1).sum()) for h in parts), shuffles)


def self_check(held: pd.DataFrame, opens: pd.DataFrame, *, members: pd.DataFrame | None = None,
               halves: Halves = TUNING, trials: int = 400, shuffles: int = 2000, seed: int = 0,
               allow_reserved: bool = False) -> Checks:
    """Plant an effect the test should find, and score random dates it should not.

    The planted effect is twice the size the test claims to be able to detect. Everything here is
    done on dates at least ``MIN_SHIFT`` days from the signal's own, and those are left out of the
    shifts too: a signal built from past moves has unusual returns around its own dates.
    """
    parts = _split(held, opens, members, halves, allow_reserved)
    if min(len(h.held) for h in parts) < _LONG_ENOUGH:
        raise ValueError(f"the self-check needs at least {_LONG_ENOUGH} days in each period")
    rng = np.random.default_rng(seed)
    shifted = [_all_shifts(h, True) for h in parts]
    spread = _spread(parts, True)
    at = _away(shifted, 1, rng)[0]
    size = 2 * _detectable(shifted, spread, 1.0, seed)
    planted_p = 1.0
    if np.isfinite(size):
        planted = [_Shifts(np.roll(s.total, -k) + size * d.total, np.roll(s.weight, -k),
                           s.everything + size * d.everything, s.count, s.single)
                   for s, d, k in zip(shifted, spread, at)]
        planted_p = _p_away(planted, at, shuffles, rng)
    alarms = 0
    for at in _away(shifted, trials, rng):
        turned = [_turn(s, k) for s, k in zip(shifted, at)]
        alarms += _p_away(turned, at, shuffles, rng) < 0.05
    return Checks(size * _BPS, planted_p, alarms / trials)


# -- internals -------------------------------------------------------------------------------

@dataclass(frozen=True)
class _Shifts:
    """For every circular shift k: the sum of returns held, and what it is divided by."""

    total: np.ndarray
    weight: np.ndarray
    everything: float      # one symbol only: all returns, and how many, to get the days not held
    count: float
    single: bool


def _as_bool(frame: pd.DataFrame, name: str) -> np.ndarray:
    values = frame.to_numpy()
    if values.dtype != bool:
        raise ValueError(f"{name} must be True or False everywhere, not {values.dtype}")
    return values


def _check_frames(held: pd.DataFrame, opens: pd.DataFrame, members: pd.DataFrame | None) -> None:
    for name, frame in (("signals", held), ("members", members)):
        if frame is None:
            continue
        _as_bool(frame, name)
        if not frame.index.equals(opens.index) or not frame.columns.equals(opens.columns):
            raise ValueError(f"{name} and opens must have the same days and symbols")
    if not (opens.index.is_monotonic_increasing and opens.index.is_unique):
        raise ValueError("days must be in order with no repeats")
    if (opens <= 0).to_numpy().any() or np.isinf(opens.to_numpy(dtype=float)).any():
        raise ValueError("opening prices must be above zero")


def _check_halves(halves: Halves, allow_reserved: bool) -> None:
    if not halves:
        raise ValueError("give at least one period to score")
    last = None
    for a, b in halves:
        start, end = pd.Timestamp(a), pd.Timestamp(b)
        if start >= end or (last is not None and start <= last):
            raise ValueError("periods must be in order and not overlap")
        last = end
        if not allow_reserved and any(start <= pd.Timestamp(d) and end >= pd.Timestamp(c)
                                      for c, d in RESERVED):
            raise ValueError(f"{a} to {b} touches reserved years (2009-18, 2023 on). Only the "
                             "conductor opens those, with allow_reserved=True")


def _split(held: pd.DataFrame, opens: pd.DataFrame, members: pd.DataFrame | None,
           halves: Halves, allow_reserved: bool) -> list[_Half]:
    _check_frames(held, opens, members)
    _check_halves(halves, allow_reserved)
    out = []
    for a, b in halves:
        px = opens.loc[a:b]
        if len(px) <= 3 * MIN_SHIFT:
            raise ValueError(f"only {len(px)} days of prices from {a} to {b}")
        # The last day has no next open inside the half, so nothing outside it is ever used.
        moves = (px.shift(-1) / px - 1).to_numpy(dtype=float)
        ok = np.isfinite(moves)
        if members is not None:
            ok &= members.loc[a:b].to_numpy()
        moves = np.where(ok, moves, 0.0)
        if moves.shape[1] > 1:
            average = moves.sum(axis=1) / np.maximum(ok.sum(axis=1), 1)
            moves = np.where(ok, moves - average[:, None], 0.0)
        out.append(_Half(held.loc[a:b].to_numpy(), moves, ok))
    return out


def _delay(held: np.ndarray) -> np.ndarray:
    return np.vstack([np.zeros((1, held.shape[1]), dtype=bool), held[:-1]])


def _entries(h: _Half) -> np.ndarray:
    """The first scored day of each unbroken holding.

    A holding that starts before the name has a usable return still pays, on its first scored day,
    and a gap in the prices part way through does not make it pay twice.
    """
    out = np.zeros_like(h.held)
    paid = np.zeros(h.held.shape[1], dtype=bool)
    for t in range(len(h.held)):
        out[t] = h.held[t] & h.ok[t] & ~paid
        paid = h.held[t] & (paid | out[t])
    return out


def _charge(h: _Half, cost_bps: float) -> _Half:
    """The whole round trip is charged on the first scored day of each holding."""
    return _Half(h.held, h.returns - cost_bps / _BPS * _entries(h), h.ok)


def _all_shifts(h: _Half, by_day: bool) -> _Shifts:
    held = h.held.astype(float)
    days = len(held)
    # [t, s]: the holdings of day s, given the returns of day t. A shift reads one wrapped diagonal.
    gain, names = h.returns @ held.T, h.ok.astype(float) @ held.T
    if by_day:
        gain = np.divide(gain, names, out=np.zeros_like(gain), where=names > 0)
        names = (names > 0).astype(float)
    t = np.arange(days)
    total, weight = np.empty(days), np.empty(days)
    for k in range(days):
        s = (t - k) % days
        total[k], weight[k] = gain[t, s].sum(), names[t, s].sum()
    return _Shifts(total, weight, float(h.returns.sum()), float(h.ok.sum()), held.shape[1] == 1)


def _turn(s: _Shifts, k: int) -> _Shifts:
    """The same table as if the holdings had really been ``k`` days later."""
    return _Shifts(np.roll(s.total, -k), np.roll(s.weight, -k), s.everything, s.count, s.single)


def _combine(shifted: Sequence[_Shifts], pick: Sequence[np.ndarray]) -> np.ndarray:
    total = np.sum([s.total[k] for s, k in zip(shifted, pick)], axis=0)
    weight = np.sum([s.weight[k] for s, k in zip(shifted, pick)], axis=0)
    with np.errstate(divide="ignore", invalid="ignore"):
        mean = total / weight
        if shifted[0].single:
            rest = sum(s.everything for s in shifted) - total
            mean = mean - rest / (sum(s.count for s in shifted) - weight)
    return np.asarray(mean, dtype=float)


def _real_and_null(shifted: Sequence[_Shifts], shuffles: int, seed: int) -> tuple[float, np.ndarray]:
    rng = np.random.default_rng(seed)
    pick = [rng.integers(MIN_SHIFT, len(s.total) - MIN_SHIFT + 1, shuffles) for s in shifted]
    null = _combine(shifted, pick)
    real = _combine(shifted, [np.array([0])] * len(shifted))[0]
    return float(real), null


def _away(shifted: Sequence[_Shifts], n: int, rng: np.random.Generator) -> list[list[int]]:
    """``n`` random dates for the signal, each at least ``MIN_SHIFT`` days from its own."""
    return [[int(rng.integers(MIN_SHIFT, len(s.total) - MIN_SHIFT + 1)) for s in shifted]
            for _ in range(n)]


def _near(shift: np.ndarray, days: int) -> np.ndarray:
    """Closer than ``MIN_SHIFT`` days to no shift at all, going round the end."""
    k = shift % days
    return (k < MIN_SHIFT) | (k > days - MIN_SHIFT)


def _allowed(days: int, at: int) -> np.ndarray:
    """Shifts from ``at`` that end up away from both ``at`` and the signal's own dates (0)."""
    shift = np.arange(days)
    return shift[~_near(shift, days) & ~_near(shift + at, days)]


def _p_away(turned: Sequence[_Shifts], at: Sequence[int], shuffles: int,
            rng: np.random.Generator) -> float:
    """p for holdings moved to ``at``, never compared with the signal's own dates."""
    allowed = [_allowed(len(s.total), k) for s, k in zip(turned, at)]
    null = _combine(turned, [rng.choice(a, shuffles) for a in allowed])
    real = float(_combine(turned, [np.array([0])] * len(turned))[0])
    return _p(real, null, 1.0, int(np.prod([len(a) for a in allowed])))


def _spread(parts: Sequence[_Half], by_day: bool) -> list[_Shifts]:
    """How much of an effect of size 1 on the held names each shift would still pick up.

    A basket that turns over slowly holds many of the same names weeks later, so the shifts it is
    compared with contain part of the effect too, and it needs a larger one to stand out.
    """
    planted = []
    for h in parts:
        on = (h.held & h.ok).astype(float)
        if on.shape[1] > 1:      # like any return, measured against the members' average
            on = np.where(h.ok, on - (on.sum(axis=1) / np.maximum(h.ok.sum(axis=1), 1))[:, None], 0.0)
        planted.append(_Half(h.held, on, h.ok))
    out = [_all_shifts(h, by_day) for h in planted]
    whole = float(_combine(out, [np.array([0])] * len(out))[0])
    if whole < 1e-9:             # every member is held, so no effect could ever show
        whole = float("nan")
    return [_Shifts(s.total / whole, s.weight, s.everything / whole, s.count, s.single) for s in out]


def _detectable(shifted: Sequence[_Shifts], spread: Sequence[_Shifts], sign: float,
                seed: int) -> float:
    """The planted effect found ``_FOUND`` of the time, over random dates for the signal.

    Planting size x moves the real figure by x and each shift by x times its share in ``spread``,
    so the x that beats a shift is known exactly, and no size has to be guessed and tried.
    """
    if min(len(h.total) for h in shifted) < _LONG_ENOUGH:
        return float("nan")
    rng = np.random.default_rng([seed, 1])
    pick, landed = [], []
    for h in shifted:                    # one row per date tried, all at once for speed
        days = len(h.total)
        at = rng.integers(MIN_SHIFT, days - MIN_SHIFT + 1, (_POWER_TRIALS, 1))
        k = np.zeros((_POWER_TRIALS, _POWER_SHUFFLES), dtype=int)
        while (bad := _near(k, days) | _near(k + at, days)).any():
            k[bad] = rng.integers(MIN_SHIFT, days - MIN_SHIFT + 1, int(bad.sum()))
        pick.append(k)
        landed.append(at)
    real = _combine(shifted, landed)
    null = _combine(shifted, [(k + at) % len(h.total) for h, k, at in zip(shifted, pick, landed)])
    left = 1 - _combine(spread, pick)
    beats = np.full(null.shape, np.inf)      # also where a shift has no figure
    np.divide(sign * (null - real), left, out=beats, where=left > 1e-9)
    beats[np.isnan(beats)] = np.inf
    needed = np.quantile(beats, 0.95, axis=1, method="higher")
    return max(0.0, float(np.quantile(needed, _FOUND, method="higher")))


def _distinct(parts: Sequence[_Half]) -> int:
    n = 1
    for h in parts:
        n *= len(h.held) - 2 * MIN_SHIFT + 1
    return n


def _p(real: float, null: np.ndarray, sign: float, distinct: int) -> float:
    """Never below what the number of different shifts can support.

    A shift with no figure counts as doing better, so gaps can only make a result look worse.
    """
    if not np.isfinite(real):
        raise ValueError("the effect cannot be worked out, so it has no p")
    beaten_by = int((np.isnan(null) | (sign * null >= sign * real)).sum())
    return max((1 + beaten_by) / (1 + len(null)), 1 / (1 + distinct))


def _effect(parts: Sequence[_Half], by_day: bool, before_costs: Sequence[_Half] | None = None) -> float:
    """bps a day. After costs, the days not held keep their own returns, which carry no costs."""
    total = weight = rest = rest_n = 0.0
    for i, h in enumerate(parts):
        on = h.held & h.ok
        names = on.sum(axis=1)
        gain = np.where(on, h.returns, 0.0).sum(axis=1)
        total += float((gain / np.maximum(names, 1)).sum() if by_day else gain.sum())
        weight += float((names > 0).sum() if by_day else names.sum())
        plain = (before_costs or parts)[i]
        rest += float(plain.returns[~on & h.ok].sum())
        rest_n += float((~on & h.ok).sum())
    if weight == 0:
        return float("nan")
    out = total / weight
    if parts[0].held.shape[1] == 1:
        out -= rest / rest_n if rest_n else float("nan")
    return out * _BPS
