"""
trading_ai.funding.matcher
==========================
Settle manual transfers by themselves, from the broker's own cash history.

No retail broker (Alpaca included) lets an individual *start* a bank
transfer by API, so the phone records the request and the owner moves the
money in the broker's app. This module closes the loop: it polls the
broker's cash deposits and withdrawals (Alpaca: ``GET /v2/account/activities``
with ``CSD``/``CSW``) and

* settles a SUBMITTED manual transfer when exactly one activity matches it
  (same direction, exact cents, from 1 day before the request to 5 business
  days after) and that activity matches no other transfer;
* flags anything ambiguous once (two equal deposits, say) for
  ``trading-ai funding settle`` and never guesses;
* records cash nobody requested as an ``external`` transfer after a grace
  period (people often deposit first and tap "request" later), so the P&L
  baseline shifts (a deposit isn't profit). Only activity dated after the
  matcher's first run counts, so history from before isn't booked again;
* fails manual transfers still unmatched after ``stale_days``. If the money
  turns up later anyway, it is booked as external cash, so totals stay right.

Every outcome goes to the audit log and, when given, the notifier.

Wiring (conductor)::

    matcher = ActivityMatcher(funding_service, AlpacaCashActivities.from_env(), notifier=...)
    matcher.run_once()      # every ~10 minutes from the engine loop
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Protocol

from loguru import logger
from sqlalchemy import Column, DateTime, MetaData, String, Table, inspect, select, text
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.engine import Connection, Engine

from trading_ai.funding.models import Direction, Transfer, TransferStatus, format_cents

if TYPE_CHECKING:
    from trading_ai.funding.service import FundingService
    from trading_ai.notify.base import Notifier

ENV_PREFIX = "TRADING_FUNDING_"

# ── schema v5 (funding_transfers.settled_by / matched_activity_id) ─────────────

def _add_column_if_table(conn: Connection, table: str, column: str, ddl_type: str) -> None:
    insp = inspect(conn)
    if not insp.has_table(table):
        return  # the funding store creates it later with the full shape
    if column not in {c["name"] for c in insp.get_columns(table)}:
        conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl_type}"))


def _v5_transfer_match(conn: Connection) -> None:
    """Schema v5: who settled a transfer, and which broker activity matched it.
    The unique index stops one broker activity from settling two transfers.
    Skips a missing table (the funding store may not exist yet)."""
    if not inspect(conn).has_table("funding_transfers"):
        return
    _add_column_if_table(conn, "funding_transfers", "settled_by", "VARCHAR(16)")
    _add_column_if_table(conn, "funding_transfers", "matched_activity_id", "VARCHAR(128)")
    conn.execute(text("CREATE UNIQUE INDEX IF NOT EXISTS ux_funding_transfers_matched_activity "
                      "ON funding_transfers (matched_activity_id)"))


def ensure_match_columns(engine: Engine) -> None:
    """Idempotent v5 step for FundingStore's own start-up."""
    with engine.begin() as conn:
        _v5_transfer_match(conn)


# ── matcher's own tables (own MetaData: no schema version needed) ──────────────

metadata = MetaData()

cash_activities = Table(
    "funding_cash_activities", metadata,
    Column("activity_id", String(128), primary_key=True),
    Column("activity_date", DateTime(timezone=True), nullable=False),
    Column("direction", String(16), nullable=False),
    Column("amount_cents", String(24), nullable=False),     # str: exact, no float
    # final: matched | external | ignored;  open: ambiguous | waiting | history
    Column("outcome", String(16), nullable=False),
    Column("transfer_id", String(64)),
    Column("note", String(255)),
    Column("first_seen_at", DateTime(timezone=True), nullable=False),
    Column("flagged_at", DateTime(timezone=True)),          # when the owner was told
)

matcher_state = Table(
    "funding_matcher_state", metadata,
    Column("key", String(64), primary_key=True),
    Column("value", String(255), nullable=False),
)

FINAL_OUTCOMES = ("matched", "external", "ignored")


# ── broker cash activity ──────────────────────────────────────────────────────

@dataclass(frozen=True)
class CashActivity:
    activity_id: str
    on: date                    # Alpaca gives the settlement date only
    direction: Direction
    amount_cents: int           # always positive
    status: str = "executed"    # Alpaca: executed | correct | canceled

    @property
    def canceled(self) -> bool:
        return self.status.lower() in ("canceled", "cancelled")


class CashActivitySource(Protocol):
    name: str

    def cash_activities(self, since: date) -> list[CashActivity]:
        """Cash deposits and withdrawals dated on or after ``since``."""
        ...


def _to_cents(raw: Any) -> int:
    """Alpaca sends net_amount as a string (sometimes a number): go through str, never float."""
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"bad net_amount {raw!r}") from exc
    return int((d * 100).to_integral_value())


def _to_date(raw: str) -> date:
    raw = raw.strip()
    if len(raw) == 10:
        return date.fromisoformat(raw)
    return datetime.fromisoformat(raw.replace("Z", "+00:00")).astimezone(UTC).date()


def parse_alpaca_activity(item: Mapping[str, Any]) -> CashActivity | None:
    """One NTA object → CashActivity. None for anything that isn't a cash move."""
    kind = str(item.get("activity_type", "")).upper()
    if kind not in ("CSD", "CSW"):
        return None
    cents = _to_cents(item.get("net_amount", "0"))
    if cents == 0:
        return None
    direction = Direction.DEPOSIT if cents > 0 else Direction.WITHDRAWAL
    return CashActivity(activity_id=str(item["id"]), on=_to_date(str(item["date"])),
                        direction=direction, amount_cents=abs(cents),
                        status=str(item.get("status") or "executed"))


class AlpacaCashActivities:
    """
    Raw ``GET /v2/account/activities?activity_types=CSD,CSW``. alpaca-py's
    TradingClient has no account-activities call, so this uses httpx with the
    same ALPACA_API_KEY / ALPACA_SECRET_KEY / ALPACA_BASE_URL as the broker.
    """

    name = "alpaca"
    PAGE_SIZE = 100
    MAX_PAGES = 20

    def __init__(self, api_key: str, secret_key: str,
                 base_url: str = "https://paper-api.alpaca.markets",
                 http: Any = None) -> None:
        if not api_key or not secret_key:
            raise ValueError("Alpaca credentials missing (ALPACA_API_KEY / ALPACA_SECRET_KEY)")
        self._headers = {"APCA-API-KEY-ID": api_key, "APCA-API-SECRET-KEY": secret_key}
        self._base = base_url.rstrip("/")
        if self._base.endswith("/v2"):
            self._base = self._base[:-3]
        self._http = http

    @classmethod
    def from_env(cls, env: Callable[[str], str | None] = os.environ.get) -> AlpacaCashActivities:
        return cls(env("ALPACA_API_KEY") or "", env("ALPACA_SECRET_KEY") or "",
                   env("ALPACA_BASE_URL") or "https://paper-api.alpaca.markets")

    def _get(self, params: dict[str, str]) -> list[dict[str, Any]]:
        import httpx

        url = f"{self._base}/v2/account/activities"
        if self._http is not None:
            resp = self._http.get(url, params=params, headers=self._headers)
        else:
            resp = httpx.get(url, params=params, headers=self._headers, timeout=15.0)
        resp.raise_for_status()
        data = resp.json()
        if not isinstance(data, list):
            raise ValueError("unexpected account activities response")
        return data

    def cash_activities(self, since: date) -> list[CashActivity]:
        out: list[CashActivity] = []
        params = {"activity_types": "CSD,CSW", "direction": "asc",
                  "after": since.isoformat(), "page_size": str(self.PAGE_SIZE)}
        for _ in range(self.MAX_PAGES):
            page = self._get(params)
            for item in page:
                act = parse_alpaca_activity(item)
                if act is not None:
                    out.append(act)
            if len(page) < self.PAGE_SIZE:
                break
            params["page_token"] = str(page[-1]["id"])
        return [a for a in out if a.on >= since]


class StaticCashActivities:
    """In-memory source for tests, demos and the paper e2e flow."""

    name = "static"

    def __init__(self, activities: Iterable[CashActivity] = ()) -> None:
        self.activities = list(activities)

    def add(self, activity: CashActivity) -> None:
        self.activities.append(activity)

    def cash_activities(self, since: date) -> list[CashActivity]:
        return [a for a in self.activities if a.on >= since]


# ── settings ──────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class MatcherSettings:
    match_before_days: int = 1          # activity may be dated up to 1 day before the request
    match_business_days: int = 5        # ... and up to 5 business days after it
    external_grace_hours: float = 48.0  # wait before booking unrequested cash
    stale_days: int = 10                # fail manual transfers unmatched after this
    lookback_days: int = 30             # how far back each poll asks the broker

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> MatcherSettings:
        """TRADING_FUNDING_MATCH_WINDOW_DAYS, TRADING_FUNDING_EXTERNAL_GRACE_HOURS,
        TRADING_FUNDING_STALE_DAYS."""
        env = dict(os.environ) if env is None else env
        kwargs: dict[str, Any] = {}
        if raw := env.get(ENV_PREFIX + "MATCH_WINDOW_DAYS", "").strip():
            kwargs["match_business_days"] = int(raw)
        if raw := env.get(ENV_PREFIX + "EXTERNAL_GRACE_HOURS", "").strip():
            kwargs["external_grace_hours"] = float(raw)
        if raw := env.get(ENV_PREFIX + "STALE_DAYS", "").strip():
            kwargs["stale_days"] = int(raw)
        return cls(**kwargs)


def add_business_days(start: date, days: int) -> date:
    """Weekdays only. Bank holidays are ignored: the window is a little short then,
    and an unmatched transfer is flagged rather than guessed."""
    d = start
    left = days
    while left > 0:
        d += timedelta(days=1)
        if d.weekday() < 5:
            left -= 1
    return d


@dataclass
class MatchReport:
    matched: list[tuple[str, str]]          # (transfer_id, activity_id)
    external: list[str]                     # activity ids booked as external cash
    flagged: list[str]                      # activity or transfer ids newly flagged
    failed: list[str]                       # stale transfer ids failed

    @property
    def changed(self) -> bool:
        return bool(self.matched or self.external or self.failed)


# ── the matcher ───────────────────────────────────────────────────────────────

class ActivityMatcher:
    def __init__(self, service: FundingService, source: CashActivitySource, *,
                 settings: MatcherSettings | None = None,
                 notifier: Notifier | None = None,
                 clock: Callable[[], datetime] | None = None) -> None:
        self.service = service
        self.store = service.store
        self.source = source
        self.settings = settings or MatcherSettings()
        self.notifier = notifier
        self._now = clock or service._now
        metadata.create_all(self.store.engine)
        ensure_match_columns(self.store.engine)

    # baseline ---------------------------------------------------------------

    @property
    def baseline(self) -> date:
        """The day the matcher first ran. Unrequested cash dated on or before it is
        history, never booked (it is already in the broker's cash and in the
        engine's starting capital)."""
        # One baseline per book (schema v6); a book that ran before v6 keeps
        # the shared legacy "baseline" row by copying it on first use.
        key = "baseline" if self.store.book is None else f"baseline:{self.store.book}"[:64]
        with self.store.engine.begin() as conn:
            row = conn.execute(select(matcher_state.c.value)
                               .where(matcher_state.c.key == key)).first()
            if row is not None:
                return date.fromisoformat(row.value)
            legacy = conn.execute(select(matcher_state.c.value)
                                  .where(matcher_state.c.key == "baseline")).first()
            value = legacy.value if legacy is not None else self._now().date().isoformat()
            conn.execute(matcher_state.insert().values(key=key, value=value))
            return date.fromisoformat(value)

    # main entry -------------------------------------------------------------

    def run_once(self) -> MatchReport:
        """Poll the broker once and act. Never raises (logs instead), so it is
        safe to call from the engine loop."""
        report = MatchReport([], [], [], [])
        try:
            self._run(report)
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Funding matcher: poll failed: {exc}")
        return report

    def _run(self, report: MatchReport) -> None:
        baseline = self.baseline
        now = self._now()
        since = max(baseline - timedelta(days=self.settings.lookback_days),
                    now.date() - timedelta(days=self.settings.lookback_days))
        activities = {a.activity_id: a for a in self.source.cash_activities(since)}
        seen = self._seen()

        open_acts = []
        for act in activities.values():
            row = seen.get(act.activity_id)
            if row is not None and row["outcome"] in FINAL_OUTCOMES:
                continue
            if act.canceled:
                self._record(act, "ignored", note="canceled at the broker")
                continue
            open_acts.append(act)

        pending = self._pending_manual()
        # Candidates both ways; settle only one-to-one pairs.
        cands = {a.activity_id: [t for t in pending if self._fits(a, t)] for a in open_acts}
        by_transfer: dict[str, list[str]] = {}
        for aid, ts in cands.items():
            for t in ts:
                by_transfer.setdefault(t.transfer_id, []).append(aid)

        for act in open_acts:
            ts = cands[act.activity_id]
            unique = len(ts) == 1 and by_transfer[ts[0].transfer_id] == [act.activity_id]
            if unique:
                t = ts[0]
                settled = self.service.settle_from_broker(t.transfer_id, act.activity_id)
                if settled.status == TransferStatus.SETTLED:
                    self._record(act, "matched", transfer_id=t.transfer_id)
                    report.matched.append((t.transfer_id, act.activity_id))
                    self._notify(f"{t.direction.value.capitalize()} settled",
                                 f"{format_cents(t.amount_cents)} arrived at the broker; "
                                 f"{t.transfer_id} settled automatically.", "default")
                continue
            if ts:  # ambiguous: several transfers, or a transfer wanted by several activities
                ids = ", ".join(sorted({t.transfer_id for t in ts}))
                if self._flag(act, seen, "ambiguous",
                              f"matches {ids}; settle by hand with trading-ai funding settle"):
                    report.flagged.append(act.activity_id)
                    self._notify("Transfer needs you",
                                 f"A {act.direction.value} of {format_cents(act.amount_cents)} "
                                 f"on {act.on} matches more than one request ({ids}). "
                                 "Run: trading-ai funding settle <id>", "high")
                continue
            # Nobody asked for this cash.
            if act.on <= baseline:
                # History: never booked as external, but still free to match a request.
                self._record(act, "history", note="on or before the matcher's baseline")
                continue
            grace_until = datetime.combine(act.on, datetime.min.time(), UTC) + timedelta(
                hours=self.settings.external_grace_hours)
            if now < grace_until:
                self._record(act, "waiting", note="no request yet; waiting before booking")
                continue
            t = self.service.record_external(act.direction, act.amount_cents, act.activity_id,
                                             datetime.combine(act.on, datetime.min.time(), UTC))
            self._record(act, "external", transfer_id=t.transfer_id)
            report.external.append(act.activity_id)
            self._notify("Unrequested cash recorded",
                         f"A {act.direction.value} of {format_cents(act.amount_cents)} on "
                         f"{act.on} had no request in the app; booked as external cash.", "high")

        self._fail_stale(report, now)

    # rules ------------------------------------------------------------------

    def _fits(self, act: CashActivity, t: Transfer) -> bool:
        if act.direction != t.direction or act.amount_cents != t.amount_cents:
            return False
        created = t.created_at.astimezone(UTC).date()
        earliest = created - timedelta(days=self.settings.match_before_days)
        latest = add_business_days(created, self.settings.match_business_days)
        return earliest <= act.on <= latest

    def _pending_manual(self) -> list[Transfer]:
        return [t for t in self.store.list_transfers(limit=500,
                                                     statuses=[TransferStatus.SUBMITTED])
                if t.provider == "manual"]

    def _fail_stale(self, report: MatchReport, now: datetime) -> None:
        cutoff = now - timedelta(days=self.settings.stale_days)
        for t in self._pending_manual():
            if t.created_at <= cutoff:
                reason = (f"no matching broker activity within {self.settings.stale_days} days; "
                          "if the money moves later it is booked as external cash")
                self.service.mark_failed(t.transfer_id, reason, actor="matcher")
                report.failed.append(t.transfer_id)
                self._notify("Transfer marked failed",
                             f"{t.direction.value.capitalize()} of {format_cents(t.amount_cents)}"
                             f" ({t.transfer_id}) never showed up at the broker.", "high")

    # bookkeeping ------------------------------------------------------------

    def _seen(self) -> dict[str, dict[str, Any]]:
        with self.store.engine.connect() as conn:
            return {r["activity_id"]: dict(r)
                    for r in conn.execute(select(cash_activities)).mappings()}

    def _record(self, act: CashActivity, outcome: str, transfer_id: str | None = None,
                note: str | None = None, flagged: bool = False) -> None:
        now = self._now()
        values = {"activity_date": datetime.combine(act.on, datetime.min.time(), UTC),
                  "direction": act.direction.value, "amount_cents": str(act.amount_cents),
                  "outcome": outcome, "transfer_id": transfer_id, "note": note}
        with self.store.engine.begin() as conn:
            dialect = conn.dialect.name
            ins_mod = postgresql if dialect == "postgresql" else sqlite
            stmt = ins_mod.insert(cash_activities).values(
                activity_id=act.activity_id, first_seen_at=now,
                flagged_at=now if flagged else None, **values)
            set_ = dict(values)
            if flagged:
                set_["flagged_at"] = now
            conn.execute(stmt.on_conflict_do_update(index_elements=["activity_id"], set_=set_))
            if outcome in ("matched", "external") or flagged:
                self.store.audit("matcher", f"funding.match.{outcome}", "ok",
                                 transfer_id or act.activity_id, conn=conn,
                                 activity_id=act.activity_id, on=act.on.isoformat(),
                                 amount=format_cents(act.amount_cents),
                                 direction=act.direction.value)

    def _flag(self, act: CashActivity, seen: dict[str, dict[str, Any]], outcome: str,
              note: str) -> bool:
        """Record the activity; True only the first time it is flagged."""
        first = seen.get(act.activity_id, {}).get("flagged_at") is None
        self._record(act, outcome, note=note, flagged=first)
        return first

    def _notify(self, title: str, message: str, priority: str) -> None:
        if self.notifier is None:
            return
        from trading_ai.notify.base import Alert

        try:
            self.notifier.send(Alert(title=title, message=message,
                                     priority=priority,  # type: ignore[arg-type]
                                     tags=("moneybag",), kind="funding"))
        except Exception as exc:  # noqa: BLE001
            logger.error(f"Funding matcher: alert failed: {exc}")
